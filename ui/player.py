import base64
import ctypes
import json
import os
import queue
import re
import signal
import socket
import subprocess
import threading
import time

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk, Pango

from db import DATA_DIR
from trackers import download_opensubtitle, fetch_skip_stamps, search_opensubtitles, sync_episode_to_anilist

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SUBS_DIR = os.path.join(DATA_DIR, "subtitles")
MPV_SOCK = os.path.join(DATA_DIR, "mpv.sock")
os.makedirs(SUBS_DIR, exist_ok=True)

ASPECT_MODES = [
    ("Fit", "-1", 0.0, "no"),
    ("16:9", "16:9", 0.0, "no"),
    ("4:3", "4:3", 0.0, "no"),
    ("16:10", "16:10", 0.0, "no"),
    ("Fill", "-1", 1.0, "no"),
    ("Orig", "-1", 0.0, "yes"),
]


_SUB_LANG_ALIASES = {
    "en": ("en", "eng", "english"),
    "hi": ("hi", "hin", "hindi"),
    "ja": ("ja", "jpn", "japanese"),
    "es": ("es", "spa", "spanish", "espanol", "español"),
    "fr": ("fr", "fre", "fra", "french", "français"),
    "ar": ("ar", "ara", "arabic"),
}


def sub_slang_list(pref_code: str) -> tuple:
    code = (pref_code or "en").strip().lower()
    return _SUB_LANG_ALIASES.get(code, (code,))


def sub_lang_matches(sub_lang_str: str, pref_code: str) -> bool:
    s = (sub_lang_str or "").strip().lower()
    code = (pref_code or "en").strip().lower()
    if not s or not code:
        return False
    aliases = sub_slang_list(code)
    tokens = set(re.findall(r"[a-z\u00c0-\u017f]+", s))
    return any(a in tokens for a in aliases) or any(s.startswith(a) for a in aliases if len(a) > 2)


def pick_preferred_sub_idx(subtitles: list, pref_code: str) -> int:
    best_idx = 0
    best_rank = 99
    for idx, sb in enumerate(subtitles or [], start=1):
        lang = str(sb.get("lang") or "")
        if not sub_lang_matches(lang, pref_code):
            continue
        low = lang.lower()
        rank = 1 if ("forced" in low or "sdh" in low or "signs" in low) else 0
        if rank < best_rank:
            best_rank = rank
            best_idx = idx
            if rank == 0:
                break
    return best_idx


def fmt_time(sec: float) -> str:
    sec = max(0, int(sec or 0))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def is_unplayable_drm_link(link: dict) -> bool:
    """True when a DRM stream requires multi-key ClearKey or Widevine CDM unsupported by mpv."""
    if not link.get("isDrm"):
        return False
    raw = (link.get("key") or "").strip()
    if not raw or '","kid"' in raw or '"kty"' in raw or "," in raw:
        return True
    return not bool(decode_drm_key_hex(raw))


def decode_drm_key_hex(raw_key: str) -> str:
    """Normalize base64/base64url or hex ClearKey into 32-char lowercase hex."""
    s = (raw_key or "").strip()
    if not s:
        return ""
    if len(s) == 32 and all(c in "0123456789abcdefABCDEF" for c in s):
        return s.lower()
    try:
        padded = s + "=" * ((4 - len(s) % 4) % 4)
        return base64.urlsafe_b64decode(padded.encode("ascii")).hex()
    except Exception:
        return ""


def _split_stream_headers(link: dict) -> tuple:
    """Extract clean (referer, user_agent, headers_dict) handling ExoPlayer-style '&Key=Val' in User-Agent."""
    headers = dict(link.get("headers") or {})
    hdr_ref = headers.pop("Referer", None) or headers.pop("referer", None) or ""
    referer = link.get("referer") or hdr_ref
    ua = headers.pop("User-Agent", None) or headers.pop("user-agent", None) or ""
    if ua and ("&Referer=" in ua or "&Origin=" in ua or "|Referer=" in ua or "|Origin=" in ua):
        sep = "&" if "&" in ua else "|"
        parts = ua.split(sep)
        ua = parts[0].strip()
        for part in parts[1:]:
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            kl, val = k.strip().lower(), v.strip()
            if kl == "referer" and val and not referer:
                referer = val
            elif kl == "origin" and val and "Origin" not in headers and "origin" not in headers:
                headers["Origin"] = val
            elif kl == "cookie" and val and "Cookie" not in headers and "cookie" not in headers:
                headers["Cookie"] = val
    return referer, ua, headers


def make_vlc_btn(icon_name: str, tooltip: str, css_class: str = "cs-vlc-btn") -> Gtk.Button:
    btn = Gtk.Button()
    btn.set_can_focus(False)
    img = Gtk.Image.new_from_icon_name(icon_name, Gtk.IconSize.MENU)
    btn.add(img)
    btn.set_tooltip_text(tooltip)
    btn.get_style_context().add_class(css_class)
    return btn


class MpvPlayerBox(Gtk.Box):
    def __init__(self, db, on_back=None, on_episode_nav=None, on_prefetch_next=None, on_episode_select=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.db = db
        self.on_back = on_back
        self.on_episode_nav = on_episode_nav
        self.on_prefetch_next = on_prefetch_next
        self.on_episode_select = on_episode_select

        self._proc = None
        self._sock = None
        self._sock_lock = threading.Lock()
        self._ipc_out_q = queue.Queue()
        self._stop_ipc = threading.Event()
        self._ipc_thread = None
        self._ui_timer = None

        self._seeking = False
        self._mpv_seeking = False
        self._seek_seq = 0
        self._seek_acked = True
        self._seek_ignore_adj_cb = False
        self._seek_lock_until = 0.0
        self._seek_target_pos = 0.0
        self._last_seek_ts = 0.0
        self._awaiting_seek_restart = False
        self._seek_debounce_id = 0
        self._paused = False
        self._muted = False
        self._volume = int(float(self.db.get_setting("player_volume", "100")))
        self._duration = 0.0
        self._position = 0.0
        self._last_save = 0.0
        self._playback_gen = 0

        self._locked = False
        self._controls_visible = True
        self._popover_open = False
        self._active_menu = None
        self._last_activity = time.time()
        self._last_pointer = None
        self._aspect_idx = 0
        self._speed = float(self.db.get_setting("default_speed", "1.0") or "1.0")
        self._active_sub_idx = 0
        self._user_picked_sub = False
        self._sub_delay = 0.0
        self._mpv_sub_tracks = []
        self._mpv_audio_tracks = []
        self._active_audio_id = None
        self._anilist_synced = False
        self._hud_until = 0.0
        self._is_live = False
        self._launch_time = 0.0
        self._got_headers = False
        self._got_media = False
        self._resume_pos = 0.0
        self._skip_stamps = []
        self._active_skip_stamp = None
        self._explicit_dismissed_skips = set()
        self._dismissed_fallback_next_ep = False
        self._fallback_outro_range = None
        self._auto_skipped = set()
        self._eof_handled = False
        self._skip_lookup_done = False
        self._prefetched_next = False

        self._meta = {}
        self._links = []
        self._subtitles = []
        self._current_link_idx = 0

        self._build_ui()

    def _build_ui(self):
        self.get_style_context().add_class("cs-player-surface")
        # Video starts at y=0 flush against top of screen/window (zero top bar cutting video)
        self.video_area = Gtk.DrawingArea()
        self.video_area.get_style_context().add_class("cs-player-surface")
        self.video_area.set_hexpand(True)
        self.video_area.set_vexpand(True)
        self.video_area.set_can_focus(True)
        self.video_area.set_app_paintable(True)
        self.video_area.connect("draw", self._on_video_draw)
        self.video_area.add_events(
            Gdk.EventMask.KEY_PRESS_MASK
            | Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
        )
        self.video_area.connect("button-press-event", self._on_video_click)
        self.video_area.connect("motion-notify-event", lambda *_: self._wake_controls() or False)
        self.pack_start(self.video_area, True, True, 0)

        # Locked-mode slim unlock bar (SLIDE_UP collapses to 0px when hidden)
        self.lock_revealer = Gtk.Revealer()
        self.lock_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_UP)
        self.lock_revealer.set_transition_duration(180)
        lock_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        lock_bar.get_style_context().add_class("cs-lock-bar")
        self.unlock_btn = Gtk.Button()
        self.unlock_btn.set_can_focus(False)
        unlock_box = Gtk.Box(spacing=5)
        unlock_box.pack_start(Gtk.Image.new_from_icon_name("system-lock-screen-symbolic", Gtk.IconSize.MENU), False, False, 0)
        unlock_box.pack_start(Gtk.Label(label="Unlock"), False, False, 0)
        self.unlock_btn.add(unlock_box)
        self.unlock_btn.get_style_context().add_class("cs-vlc-pill")
        self.unlock_btn.connect("clicked", lambda *_: self.set_locked(False))
        lock_bar.pack_end(self.unlock_btn, False, False, 0)
        self.lock_revealer.add(lock_bar)
        self.lock_revealer.set_reveal_child(False)
        self.pack_start(self.lock_revealer, False, False, 0)

        # Smooth Intro/Outro/Recap Skip popup revealer (0px when idle)
        self.skip_revealer = Gtk.Revealer()
        self.skip_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_UP)
        self.skip_revealer.set_transition_duration(180)
        skip_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        skip_bar.get_style_context().add_class("cs-skip-bar")

        skip_pill_wrap = Gtk.Box(spacing=4)
        skip_pill_wrap.get_style_context().add_class("cs-skip-pill")
        self.skip_action_btn = Gtk.Button()
        self.skip_action_btn.set_relief(Gtk.ReliefStyle.NONE)
        self.skip_action_btn.set_can_focus(False)
        skip_btn_box = Gtk.Box(spacing=6)
        self.skip_action_lbl = Gtk.Label(label="Skip Intro")
        skip_btn_box.pack_start(self.skip_action_lbl, False, False, 0)
        skip_btn_box.pack_start(Gtk.Image.new_from_icon_name("media-skip-forward-symbolic", Gtk.IconSize.MENU), False, False, 0)
        self.skip_action_btn.add(skip_btn_box)
        self.skip_action_btn.get_style_context().add_class("cs-skip-btn")
        self.skip_action_btn.set_tooltip_text("Skip segment (S)")
        self.skip_action_btn.connect("clicked", lambda *_: self._trigger_skip_action())

        self.skip_dismiss_btn = Gtk.Button()
        self.skip_dismiss_btn.set_relief(Gtk.ReliefStyle.NONE)
        self.skip_dismiss_btn.set_can_focus(False)
        self.skip_dismiss_btn.add(Gtk.Image.new_from_icon_name("window-close-symbolic", Gtk.IconSize.MENU))
        self.skip_dismiss_btn.get_style_context().add_class("cs-skip-close")
        self.skip_dismiss_btn.set_tooltip_text("Dismiss")
        self.skip_dismiss_btn.connect("clicked", lambda *_: self._dismiss_active_skip())

        skip_pill_wrap.pack_start(self.skip_action_btn, False, False, 0)
        skip_pill_wrap.pack_start(self.skip_dismiss_btn, False, False, 0)
        skip_bar.pack_end(skip_pill_wrap, False, False, 4)
        self.skip_revealer.add(skip_bar)
        self.skip_revealer.set_reveal_child(False)
        self.pack_start(self.skip_revealer, False, False, 0)

        # Single compact VLC-style bottom dock (SLIDE_UP collapses to 0px so video fills 100%)
        self.bottom_revealer = Gtk.Revealer()
        self.bottom_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_UP)
        self.bottom_revealer.set_transition_duration(180)

        bar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        bar.get_style_context().add_class("cs-vlc-bar")

        # Slim seek row
        seek_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.pos_lbl = Gtk.Label(label="00:00")
        self.pos_lbl.get_style_context().add_class("cs-muted")
        self.seek_adj = Gtk.Adjustment(value=0, lower=0, upper=100, step_increment=5, page_increment=5)
        self.seek_scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.seek_adj)
        self.seek_scale.set_can_focus(False)
        self.seek_scale.set_draw_value(False)
        self.seek_scale.get_style_context().add_class("cs-slim-scale")
        self.seek_scale.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
            | Gdk.EventMask.SCROLL_MASK
        )
        self.seek_scale.connect("button-press-event", self._on_seek_start)
        self.seek_scale.connect("motion-notify-event", self._on_seek_motion)
        self.seek_scale.connect("button-release-event", self._on_seek_end)
        self.seek_scale.connect("grab-broken-event", self._on_seek_grab_broken)
        self.seek_scale.connect("scroll-event", self._on_seek_scroll)
        self.seek_scale.connect("value-changed", self._on_seek_value_changed)
        self.seek_scale.connect_after("draw", self._draw_seek_skip_markers)
        self.dur_lbl = Gtk.Label(label="00:00")
        self.dur_lbl.get_style_context().add_class("cs-muted")
        self.hud_lbl = Gtk.Label(label="")
        self.hud_lbl.get_style_context().add_class("cs-vlc-hud")
        self.hud_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self.hud_lbl.set_max_width_chars(28)
        self.hud_lbl.set_no_show_all(True)

        # Keep seek_scale permanently 100% width; never pack HUD inside seek_row
        seek_row.pack_start(self.pos_lbl, False, False, 0)
        seek_row.pack_start(self.seek_scale, True, True, 0)
        seek_row.pack_start(self.dur_lbl, False, False, 0)
        bar.pack_start(seek_row, False, False, 0)

        # Compact single VLC control strip
        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)

        self.back_btn = make_vlc_btn("go-previous-symbolic", "Back")
        self.back_btn.connect("clicked", lambda *_: self._handle_back())
        btn_row.pack_start(self.back_btn, False, False, 0)

        self.prev_ep_btn = make_vlc_btn("media-skip-backward-symbolic", "Previous Episode")
        self.prev_ep_btn.connect("clicked", lambda *_: self._nav_ep(-1))
        btn_row.pack_start(self.prev_ep_btn, False, False, 0)

        self.play_icon = Gtk.Image.new_from_icon_name("media-playback-pause-symbolic", Gtk.IconSize.MENU)
        self.play_btn = Gtk.Button()
        self.play_btn.set_can_focus(False)
        self.play_btn.add(self.play_icon)
        self.play_btn.set_tooltip_text("Play / Pause (Space)")
        self.play_btn.get_style_context().add_class("cs-vlc-play")
        self.play_btn.connect("clicked", lambda *_: (self._wake_controls(), self.toggle_pause()))
        btn_row.pack_start(self.play_btn, False, False, 0)

        self.next_ep_btn = make_vlc_btn("media-skip-forward-symbolic", "Next Episode (N)")
        self.next_ep_btn.connect("clicked", lambda *_: self._nav_ep(1))
        btn_row.pack_start(self.next_ep_btn, False, False, 0)

        self.ep_btn = Gtk.Button()
        self.ep_btn.set_can_focus(False)
        self.ep_btn.get_style_context().add_class("cs-vlc-pill")
        self.ep_btn.set_no_show_all(True)
        ep_inner = Gtk.Box(spacing=4)
        ep_inner.pack_start(Gtk.Image.new_from_icon_name("view-list-symbolic", Gtk.IconSize.MENU), False, False, 0)
        self.ep_lbl = Gtk.Label(label="Episodes")
        ep_inner.pack_start(self.ep_lbl, False, False, 0)
        self.ep_btn.add(ep_inner)
        self.ep_btn.set_tooltip_text("Switch Episode")
        self.ep_btn.connect("clicked", lambda *_: self._open_episode_popover())
        btn_row.pack_start(self.ep_btn, False, False, 2)

        # Slim VLC Volume icon + slider
        self.vol_icon = Gtk.Image.new_from_icon_name("audio-volume-high-symbolic", Gtk.IconSize.MENU)
        self.vol_btn = Gtk.Button()
        self.vol_btn.set_can_focus(False)
        self.vol_btn.add(self.vol_icon)
        self.vol_btn.set_tooltip_text("Mute (M)")
        self.vol_btn.get_style_context().add_class("cs-vlc-btn")
        self.vol_btn.connect("clicked", lambda *_: (self._wake_controls(), self.toggle_mute()))
        btn_row.pack_start(self.vol_btn, False, False, 0)

        self.vol_adj = Gtk.Adjustment(value=self._volume, lower=0, upper=100, step_increment=5, page_increment=10)
        self.vol_scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.vol_adj)
        self.vol_scale.set_can_focus(False)
        self.vol_scale.set_draw_value(False)
        self.vol_scale.set_size_request(76, -1)
        self.vol_scale.get_style_context().add_class("cs-slim-scale")
        self.vol_scale.set_tooltip_text("Volume")
        self.vol_scale.connect("value-changed", self._on_volume_changed)
        btn_row.pack_start(self.vol_scale, False, False, 0)

        # Title cleanly truncated in middle spacer
        self.title_lbl = Gtk.Label(label="Player")
        self.title_lbl.set_xalign(0)
        self.title_lbl.set_ellipsize(3)
        self.title_lbl.get_style_context().add_class("cs-muted")
        btn_row.pack_start(self.title_lbl, True, True, 8)
        btn_row.pack_start(self.hud_lbl, False, False, 4)

        # Source selector pill
        self.source_btn = Gtk.Button()
        self.source_btn.set_can_focus(False)
        self.source_btn.get_style_context().add_class("cs-vlc-pill")
        src_inner = Gtk.Box(spacing=4)
        self.source_lbl = Gtk.Label(label="Source")
        self.source_lbl.set_ellipsize(3)
        self.source_lbl.set_max_width_chars(32)
        src_inner.pack_start(self.source_lbl, False, False, 0)
        src_inner.pack_start(Gtk.Image.new_from_icon_name("pan-down-symbolic", Gtk.IconSize.MENU), False, False, 0)
        self.source_btn.add(src_inner)
        self.source_btn.set_tooltip_text("Source / Quality")
        self.source_btn.connect("clicked", lambda *_: self._open_source_popover())
        btn_row.pack_start(self.source_btn, False, False, 0)

        # Audio track switcher button
        self.audio_btn = make_vlc_btn("audio-speakers-symbolic", "Audio Track (A)")
        self.audio_btn.connect("clicked", lambda *_: self._open_audio_popover())
        btn_row.pack_start(self.audio_btn, False, False, 0)

        # Subtitles icon button
        self.sub_btn = make_vlc_btn("media-view-subtitles-symbolic", "Subtitles (C)")
        self.sub_btn.connect("clicked", lambda *_: self._open_sub_popover())
        btn_row.pack_start(self.sub_btn, False, False, 0)

        # Speed selector pill
        self.speed_btn = Gtk.Button()
        self.speed_btn.set_can_focus(False)
        self.speed_btn.get_style_context().add_class("cs-vlc-pill")
        self.speed_lbl = Gtk.Label(label="1.0x")
        self.speed_btn.add(self.speed_lbl)
        self.speed_btn.set_tooltip_text("Playback Speed")
        self.speed_btn.connect("clicked", lambda *_: self._open_speed_popover())
        btn_row.pack_start(self.speed_btn, False, False, 0)

        # Aspect ratio pill (distinct display icon + label, separate from fullscreen)
        self.ratio_btn = Gtk.Button()
        self.ratio_btn.set_can_focus(False)
        self.ratio_btn.get_style_context().add_class("cs-vlc-pill")
        ratio_inner = Gtk.Box(spacing=4)
        ratio_inner.pack_start(Gtk.Image.new_from_icon_name("preferences-desktop-display-symbolic", Gtk.IconSize.MENU), False, False, 0)
        self.ratio_lbl = Gtk.Label(label="Fit")
        ratio_inner.pack_start(self.ratio_lbl, False, False, 0)
        self.ratio_btn.add(ratio_inner)
        self.ratio_btn.set_tooltip_text("Aspect Ratio")
        self.ratio_btn.connect("clicked", lambda *_: self._open_ratio_popover())
        btn_row.pack_start(self.ratio_btn, False, False, 0)

        # Lock button
        self.lock_btn = make_vlc_btn("system-lock-screen-symbolic", "Lock Controls")
        self.lock_btn.connect("clicked", lambda *_: self.set_locked(True))
        btn_row.pack_start(self.lock_btn, False, False, 0)

        # Fullscreen button
        self.fs_btn = make_vlc_btn("view-fullscreen-symbolic", "Fullscreen (F)")
        self.fs_btn.connect("clicked", lambda *_: self._toggle_fullscreen())
        btn_row.pack_start(self.fs_btn, False, False, 0)

        bar.pack_start(btn_row, False, False, 0)
        self.bottom_revealer.add(bar)
        self.bottom_revealer.set_reveal_child(True)
        self.pack_start(self.bottom_revealer, False, False, 0)
        self._update_volume_icon()

    def _on_video_draw(self, _widget, cr):
        cr.set_source_rgb(0.0, 0.0, 0.0)
        cr.paint()
        return False

    def _show_hud(self, text: str, duration: float = 1.5):
        self.hud_lbl.set_text(text)
        self.hud_lbl.show()
        self._hud_until = time.time() + duration

    def _wake_controls(self):
        self._last_activity = time.time()
        if self._locked:
            if not self.lock_revealer.get_reveal_child():
                self.lock_revealer.set_reveal_child(True)
            return
        if not self._controls_visible:
            self._controls_visible = True
            self.bottom_revealer.set_reveal_child(True)

    def _hide_controls(self):
        if self._popover_open or self._seeking:
            return
        if self._locked:
            self.lock_revealer.set_reveal_child(False)
            return
        if self._paused:
            return
        if self._controls_visible:
            self._controls_visible = False
            self.bottom_revealer.set_reveal_child(False)

    def set_locked(self, locked: bool):
        self._locked = locked
        self._last_activity = time.time()
        if locked:
            self._controls_visible = False
            self.bottom_revealer.set_reveal_child(False)
            self.lock_revealer.set_reveal_child(True)
        else:
            self.lock_revealer.set_reveal_child(False)
            self._controls_visible = True
            self.bottom_revealer.set_reveal_child(True)

    def _on_video_click(self, widget, event):
        widget.grab_focus()
        self._wake_controls()
        if event.type == Gdk.EventType._2BUTTON_PRESS and event.button == 1:
            self._toggle_fullscreen()
            return True
        return False

    def handle_key_press(self, event) -> bool:
        key = Gdk.keyval_name(event.keyval)
        if self._locked:
            self._wake_controls()
            return key in ("space", "Left", "Right", "Up", "Down", "m", "M", "f", "F", "Escape")

        if key == "space":
            self._wake_controls()
            self.toggle_pause()
            return True
        if key == "Left":
            if self._is_live:
                self._wake_controls()
                self._show_hud("Live stream")
                return True
            step = self._get_skip_seconds()
            self._wake_controls()
            self._show_hud(f"-{step}s")
            self.seek_relative(-step)
            return True
        if key == "Right":
            if self._is_live:
                self._wake_controls()
                self._show_hud("Live stream")
                return True
            step = self._get_skip_seconds()
            self._wake_controls()
            self._show_hud(f"+{step}s")
            self.seek_relative(step)
            return True
        if key == "Up":
            self._wake_controls()
            self.vol_adj.set_value(min(100, self._volume + 5))
            self._show_hud(f"Vol {self._volume}%")
            return True
        if key == "Down":
            self._wake_controls()
            self.vol_adj.set_value(max(0, self._volume - 5))
            self._show_hud(f"Vol {self._volume}%")
            return True
        if key in ("m", "M"):
            self._wake_controls()
            self.toggle_mute()
            return True
        if key in ("f", "F"):
            self._wake_controls()
            self._toggle_fullscreen()
            return True
        if key in ("s", "S"):
            if self._active_skip_stamp is not None:
                self._trigger_skip_action()
                return True
        if key in ("n", "N") and not self._is_live and self._meta.get("has_next_ep"):
            self._nav_ep(1)
            return True
        if key in ("p", "P") and not self._is_live and self._meta.get("has_prev_ep"):
            self._nav_ep(-1)
            return True
        if key in ("l", "L"):
            self.set_locked(True)
            return True
        if key in ("a", "A"):
            self._wake_controls()
            self._cycle_audio_track()
            return True
        if key in ("c", "C"):
            self._wake_controls()
            self._toggle_subtitles_quick()
            return True
        if key in ("bracketleft", "bracketright"):
            speeds = [0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0]
            cur_i = min(range(len(speeds)), key=lambda i: abs(speeds[i] - self._speed))
            nxt_i = max(0, cur_i - 1) if key == "bracketleft" else min(len(speeds) - 1, cur_i + 1)
            self._speed = speeds[nxt_i]
            self.speed_lbl.set_text(f"{self._speed:g}x" if self._speed != 1.0 else "1.0x")
            self._ipc_send(["set_property", "speed", self._speed])
            self._wake_controls()
            self._show_hud(f"Speed {self._speed:g}x")
            return True
        if key == "Escape":
            top = self.get_toplevel()
            if isinstance(top, Gtk.Window) and top.get_window() and (top.get_window().get_state() & Gdk.WindowState.FULLSCREEN):
                top.unfullscreen()
                self._update_fullscreen_icon(False)
                return True
            self._handle_back()
            return True
        return False

    def _get_skip_seconds(self) -> int:
        try:
            val = int(float(self.db.get_setting("skip_seconds", "10")))
            return max(5, min(60, val))
        except Exception:
            return 10

    def _update_play_icon(self):
        icon = "media-playback-start-symbolic" if self._paused else "media-playback-pause-symbolic"
        self.play_icon.set_from_icon_name(icon, Gtk.IconSize.MENU)

    def _update_volume_icon(self):
        if self._muted or self._volume == 0:
            icon = "audio-volume-muted-symbolic"
        elif self._volume < 40:
            icon = "audio-volume-low-symbolic"
        elif self._volume < 75:
            icon = "audio-volume-medium-symbolic"
        else:
            icon = "audio-volume-high-symbolic"
        self.vol_icon.set_from_icon_name(icon, Gtk.IconSize.MENU)

    def _on_volume_changed(self, scale):
        self._volume = int(round(scale.get_value()))
        self._muted = False
        self._update_volume_icon()
        self.db.set_setting("player_volume", str(self._volume))
        self._ipc_send(["set_property", "mute", False])
        self._ipc_send(["set_property", "volume", self._volume])
        self._wake_controls()

    def toggle_mute(self):
        self._muted = not self._muted
        self._update_volume_icon()
        self._ipc_send(["set_property", "mute", self._muted])
        self._show_hud("Muted" if self._muted else f"Vol {self._volume}%")

    def _update_fullscreen_icon(self, is_fs: bool):
        icon = "view-restore-symbolic" if is_fs else "view-fullscreen-symbolic"
        img = self.fs_btn.get_child()
        if isinstance(img, Gtk.Image):
            img.set_from_icon_name(icon, Gtk.IconSize.MENU)
        self.fs_btn.set_tooltip_text("Exit Fullscreen (Esc)" if is_fs else "Fullscreen (F)")

    def _format_link_label(self, lk: dict) -> str:
        src = (lk.get("source") or "").strip()
        nm = (lk.get("name") or "").strip()
        if src and nm and nm.lower() != src.lower() and nm.lower() not in src.lower():
            base = f"{src} — {nm}"
        else:
            base = src or nm or "Stream"
        parts = [base]
        q = lk.get("quality")
        if q and int(q) > 0:
            parts.append(f"{q}p")
        if lk.get("isDrm"):
            parts.append("DRM")
        return " • ".join(parts)

    def play_media(self, meta: dict, links: list, subtitles: list = None, start_pos: float = 0.0):
        self.stop_playback()
        self._meta = meta or {}
        self._links = links or []
        self._subtitles = subtitles or []
        self._current_link_idx = 0
        self._duration = 0.0
        self._position = start_pos or 0.0
        try:
            self._aspect_idx = max(0, min(len(ASPECT_MODES) - 1, int(self.db.get_setting("default_resize_idx", "0"))))
        except Exception:
            self._aspect_idx = 0
        try:
            self._speed = float(self.db.get_setting("default_speed", "1.0") or "1.0")
        except Exception:
            self._speed = 1.0
        pref_lang = (self.db.get_setting("sub_lang", "en") or "en").strip().lower()
        self._user_picked_sub = False
        self._sub_delay = 0.0
        self._mpv_sub_tracks = []
        self._mpv_audio_tracks = []
        self._active_audio_id = None
        self._anilist_synced = False
        self._active_sub_idx = pick_preferred_sub_idx(self._subtitles, pref_lang)
        self._skip_stamps = []
        self._active_skip_stamp = None
        self._explicit_dismissed_skips = set()
        self._dismissed_fallback_next_ep = False
        self._fallback_outro_range = None
        self._auto_skipped = set()
        self._eof_handled = False
        self._skip_lookup_done = False
        self._prefetched_next = False
        self._seeking = False
        self._mpv_seeking = False
        self._seek_acked = True
        self._seek_lock_until = 0.0
        self._awaiting_seek_restart = False
        self._remove_seek_debounce()
        self.skip_revealer.set_reveal_child(False)
        self._is_live = (
            self._meta.get("kind") == "live"
            or str(self._meta.get("media_type") or "").lower() == "live"
            or (bool(self._links) and str(self._links[0].get("type") or "").upper() == "LIVE")
        )
        self.speed_lbl.set_text(f"{self._speed:g}x" if self._speed != 1.0 else "1.0x")
        self.ratio_lbl.set_text(ASPECT_MODES[self._aspect_idx][0])
        self.prev_ep_btn.set_visible(not self._is_live)
        self.next_ep_btn.set_visible(not self._is_live)
        if not self._is_live:
            self.prev_ep_btn.set_sensitive(bool(self._meta.get("has_prev_ep", False)))
            self.next_ep_btn.set_sensitive(bool(self._meta.get("has_next_ep", False)))
        eps = self._meta.get("episodes") or []
        if not self._is_live and len(eps) > 1 and self.on_episode_select:
            cur_ep_idx = int(self._meta.get("current_ep_idx", 0))
            self.ep_lbl.set_text(f"Ep {cur_ep_idx + 1}/{len(eps)}")
            for ch in self.ep_btn.get_children():
                ch.show_all()
            self.ep_btn.show()
        else:
            self.ep_btn.hide()
        self.seek_scale.set_sensitive(not self._is_live)
        self._set_seek_slider(100 if self._is_live else 0, upper=100)
        self.pos_lbl.set_text("● LIVE" if self._is_live else fmt_time(self._position))
        self.dur_lbl.set_text("Live" if self._is_live else "00:00")
        self.set_locked(False)

        title = self._meta.get("title") or "Playing"
        ep_name = self._meta.get("episode_name") or ""
        self.title_lbl.set_text(f"{title} — {ep_name}" if ep_name else title)
        self.title_lbl.set_visible(self.db.get_setting("show_player_meta", "1") == "1")

        if self._links:
            self.source_lbl.set_text(self._format_link_label(self._links[0]))
        else:
            self.source_lbl.set_text("No Source")

        self.video_area.queue_draw()
        if self._links:
            self._launch_mpv(self._links[0], start_pos=start_pos)
            self._start_skip_lookup()

    def _start_skip_lookup(self):
        if self._is_live or self.db.get_setting("enable_skip_intro", "1") != "1":
            return
        meta = dict(self._meta)
        gen = self._playback_gen

        def worker():
            try:
                stamps = fetch_skip_stamps(meta, duration_sec=self._duration)
            except Exception:
                stamps = []
            if not stamps or gen != self._playback_gen:
                return
            GLib.idle_add(lambda: self._merge_skip_stamps(stamps, gen) or False)

        threading.Thread(target=worker, daemon=True).start()

    def show_loading_state(self, title_text: str, msg: str = "Loading next episode..."):
        self.stop_playback()
        self._duration = 0.0
        self._position = 0.0
        self._skip_stamps = []
        self._active_skip_stamp = None
        self._dismissed_fallback_next_ep = False
        self._fallback_outro_range = None
        self.skip_revealer.set_reveal_child(False)
        self._set_seek_slider(0, upper=100)
        self.seek_scale.queue_draw()
        self.pos_lbl.set_text("00:00")
        self.dur_lbl.set_text("00:00")
        self.title_lbl.set_text(title_text)
        self.source_lbl.set_text("Loading...")
        self.hud_lbl.set_text(msg)
        self.hud_lbl.show()
        self._hud_until = time.time() + 25.0
        self.video_area.queue_draw()
        self._wake_controls()

    def _get_effective_skip_stamps(self) -> list:
        """Single source of truth shared by timeline markers and skip popup."""
        stamps = list(self._skip_stamps)
        has_outro = any(s["type"] in ("Outro", "Ending", "Credits", "Next Episode") for s in stamps)
        if not has_outro and self._duration >= 300 and self._meta.get("has_next_ep"):
            if self._fallback_outro_range is None:
                self._fallback_outro_range = (max(0.0, self._duration - 45.0), self._duration)
            f_start, f_end = self._fallback_outro_range
            stamps.append({"type": "Next Episode", "start": f_start, "end": f_end, "source": "End Credits"})
        return stamps

    def _draw_seek_skip_markers(self, widget, cr):
        if self._is_live or self._duration <= 0:
            return False
        stamps = self._get_effective_skip_stamps()
        if not stamps:
            return False
        try:
            rng = widget.get_range_rect()
            # Subtract GtkScale slider thumb half-width padding (~6px each side) so markers match thumb trajectory 1:1
            pad = 6.0
            rx, ry, rw, rh = rng.x + pad, rng.y, max(1.0, rng.width - 2.0 * pad), rng.height
        except Exception:
            alloc = widget.get_allocation()
            rx, ry, rw, rh = 8.0, 0.0, max(1.0, alloc.width - 16.0), float(alloc.height)
        if rw <= 10:
            return False
        # Draw subtle 2.5px bar right below the 4px trough so it never clashes with the slider knob
        bar_y = ry + rh / 2.0 + 3.0
        for st in stamps:
            s_frac = max(0.0, min(1.0, float(st["start"]) / self._duration))
            e_frac = max(s_frac, min(1.0, float(st["end"]) / self._duration))
            if e_frac <= s_frac:
                continue
            sx = rx + s_frac * rw
            sw = max(3.0, (e_frac - s_frac) * rw)
            if st["type"] == "Intro":
                cr.set_source_rgba(0.38, 0.56, 1.0, 0.85)
            elif st["type"] in ("Outro", "Ending", "Credits", "Next Episode"):
                cr.set_source_rgba(0.96, 0.62, 0.04, 0.88)
            else:
                cr.set_source_rgba(0.65, 0.45, 0.98, 0.85)
            cr.rectangle(sx, bar_y, sw, 2.5)
            cr.fill()
        return False

    def _merge_skip_stamps(self, new_stamps: list, gen: int = None):
        if gen is not None and gen != self._playback_gen:
            return
        seen = {(s["type"], int(s["start"]), int(s["end"])) for s in self._skip_stamps}
        added = False
        for st in (new_stamps or []):
            key = (st["type"], int(st["start"]), int(st["end"]))
            if key not in seen and st["end"] > st["start"] + 2:
                seen.add(key)
                self._skip_stamps.append(st)
                added = True
        if added:
            self._skip_stamps.sort(key=lambda x: x["start"])
            self.seek_scale.queue_draw()
            self._update_skip_popup()

    def _parse_mpv_chapters(self, chapters: list):
        if not isinstance(chapters, list) or not chapters:
            return
        parsed = []
        total_dur = self._duration or 0.0
        for idx, ch in enumerate(chapters):
            title = (ch.get("title") or "").strip().lower()
            start = float(ch.get("time") or 0.0)
            if idx + 1 < len(chapters):
                end = float(chapters[idx + 1].get("time") or start)
            elif total_dur > start:
                end = total_dur
            else:
                continue
            label = None
            if any(k in title for k in ("intro", "opening", " op", "op ", "title sequence")) or title in ("op", "intro", "opening"):
                label = "Intro"
            elif any(k in title for k in ("outro", "ending", "credits", " ed", "ed ")) or title in ("ed", "outro", "ending", "credits"):
                label = "Outro"
            elif "recap" in title:
                label = "Recap"
            elif "preview" in title:
                label = "Preview"
            if label and end > start + 3:
                parsed.append({"type": label, "start": start, "end": end, "source": "Chapters"})
        if parsed:
            GLib.idle_add(lambda: self._merge_skip_stamps(parsed) or False)

    def _stamp_key(self, st: dict):
        return (st["type"], round(st["start"], 1), round(st["end"], 1))

    def _dismiss_active_skip(self):
        if self._active_skip_stamp is not None:
            self._explicit_dismissed_skips.add(self._stamp_key(self._active_skip_stamp))
            if self._active_skip_stamp.get("source") == "End Credits" or self._active_skip_stamp.get("type") == "Next Episode":
                self._dismissed_fallback_next_ep = True
        self._active_skip_stamp = None
        self.skip_revealer.set_reveal_child(False)

    def _trigger_skip_action(self):
        st = self._active_skip_stamp
        if not st:
            return
        target_end = float(st["end"])
        is_outro = st["type"] in ("Outro", "Ending", "Credits", "Next Episode")
        near_eof = self._duration > 0 and target_end >= (self._duration - 22.0)
        self._active_skip_stamp = None
        self.skip_revealer.set_reveal_child(False)
        if is_outro and near_eof and self._meta.get("has_next_ep"):
            self._nav_ep(1)
            return
        jump_to = min(target_end, max(0.0, self._duration - 1.0)) if self._duration > 0 else target_end
        self._commit_seek(jump_to)
        self._show_hud(f"Skipped {st['type']}")

    def _update_skip_popup(self):
        if self._seeking:
            return
        if self._is_live or self._locked or not self._got_media or self.db.get_setting("enable_skip_intro", "1") != "1":
            if self.skip_revealer.get_reveal_child():
                self.skip_revealer.set_reveal_child(False)
            self._active_skip_stamp = None
            return
        pos = self._position
        matched = None
        for st in self._get_effective_skip_stamps():
            if st.get("source") == "End Credits" and self._dismissed_fallback_next_ep:
                continue
            if st["start"] <= pos < (st["end"] - 1.0):
                k = self._stamp_key(st)
                if k not in self._explicit_dismissed_skips:
                    matched = st
                    break

        if matched is None:
            if self._active_skip_stamp is not None:
                self._active_skip_stamp = None
                self.skip_revealer.set_reveal_child(False)
            return

        sk = self._stamp_key(matched)
        if matched["type"] == "Intro" and self.db.get_setting("auto_skip_intro", "0") == "1" and sk not in self._auto_skipped:
            self._auto_skipped.add(sk)
            self._active_skip_stamp = matched
            self._trigger_skip_action()
            return

        cur = self._active_skip_stamp
        same_item = cur is not None and (cur.get("type") == matched.get("type")) and (cur.get("source") == matched.get("source")) and abs(float(cur.get("start", 0)) - float(matched.get("start", 0))) < 2.0
        if not same_item:
            self._active_skip_stamp = matched
            is_outro = matched["type"] in ("Outro", "Ending", "Credits", "Next Episode")
            near_eof = self._duration > 0 and float(matched["end"]) >= (self._duration - 22.0)
            if is_outro and near_eof and self._meta.get("has_next_ep"):
                self.skip_action_lbl.set_text("Next Episode")
            else:
                self.skip_action_lbl.set_text(f"Skip {matched['type']}")
            self.skip_revealer.set_reveal_child(True)

    def add_extra_links(self, playback_token: str, new_links: list, new_subs: list):
        if not playback_token or playback_token != self._meta.get("playback_token"):
            return
        seen_urls = {lk.get("url") for lk in self._links}
        added = False
        for lk in (new_links or []):
            u = lk.get("url")
            if u and u not in seen_urls:
                self._links.append(lk)
                seen_urls.add(u)
                added = True
        pref_lang = (self.db.get_setting("sub_lang", "en") or "en").strip().lower()
        cur_matches_pref = (
            1 <= self._active_sub_idx <= len(self._subtitles)
            and sub_lang_matches(self._subtitles[self._active_sub_idx - 1].get("lang") or "", pref_lang)
        )
        seen_sub = {s.get("url") for s in self._subtitles}
        for sb in (new_subs or []):
            u = sb.get("url")
            if u and u not in seen_sub:
                self._subtitles.append(sb)
                seen_sub.add(u)
                lbl = sb.get("lang") or "Sub"
                should_select = (not self._user_picked_sub) and (not cur_matches_pref) and sub_lang_matches(lbl, pref_lang)
                if should_select:
                    self._active_sub_idx = len(self._subtitles)
                    cur_matches_pref = True
                if self._proc and self._proc.poll() is None:
                    self._ipc_send(["sub-add", u, "select" if should_select else "auto", lbl])
        if added and len(self._links) > 1:
            self._show_hud(f"+{len(self._links)} sources")

    def _try_next_source(self, reason: str):
        nxt = self._current_link_idx + 1
        if nxt < len(self._links):
            self._current_link_idx = nxt
            lk = self._links[nxt]
            self.source_lbl.set_text(self._format_link_label(lk))
            self._show_hud(reason)
            self._launch_mpv(lk, start_pos=self._resume_pos)

    def _launch_mpv(self, link: dict, start_pos: float = 0.0):
        self._kill_mpv()
        self._playback_gen += 1
        gen = self._playback_gen
        self._launch_time = time.time()
        self._got_headers = False
        self._got_media = False
        self._resume_pos = start_pos or 0.0

        if os.path.exists(MPV_SOCK):
            try:
                os.remove(MPV_SOCK)
            except Exception:
                pass

        hwdec = self.db.get_setting("hwdec", "auto-safe")
        external = self.db.get_setting("external_mpv", "0") == "1"
        buf_mode = self.db.get_setting("buffer_mode", "auto")
        buf_mb = {"low": "8M", "auto": "24M", "high": "64M"}.get(buf_mode, "24M")
        buf_secs = {"low": 6, "auto": 14, "high": 30}.get(buf_mode, 14)
        start_paused = self.db.get_setting("start_paused", "0") == "1"
        drc_enabled = self.db.get_setting("drc_enabled", "0") == "1"
        _, def_asp, def_ps, def_uns = ASPECT_MODES[self._aspect_idx]
        url = link["url"]
        referer, ua, headers = _split_stream_headers(link)
        is_live = self._is_live or str(link.get("type") or "").upper() == "LIVE"

        sub_scale = self.db.get_setting("sub_scale", "1.0") or "1.0"
        cmd = [
            "mpv",
            f"--hwdec={hwdec}",
            f"--volume={self._volume}",
            f"--speed={self._speed}",
            f"--sub-scale={sub_scale}",
            "--keepaspect=yes",
            f"--video-aspect-override={def_asp}",
            f"--video-unscaled={def_uns}",
            f"--panscan={def_ps}",
            "--ytdl=no",
            "--input-vo-keyboard=no",
            "--no-input-default-bindings",
            "--cursor-autohide=2500",
            "--cache=yes",
            f"--demuxer-seekable-cache={'no' if is_live else 'auto'}",
            f"--cache-secs={8 if is_live else buf_secs}",
            "--cache-pause-initial=no",
            f"--cache-pause-wait={0.5 if is_live else 0.1}",
            f"--demuxer-readahead-secs={4 if is_live else 1.5}",
            "--vd-lavc-threads=0",
            "--hr-seek=default",
            f"--demuxer-max-bytes={buf_mb}",
            "--demuxer-max-back-bytes=12M",
            f"--network-timeout={30 if is_live else 60}",
            "--video-sync=audio",
            "--framedrop=vo",
            "--keep-open=yes",
            "--no-terminal",
            f"--input-ipc-server={MPV_SOCK}",
        ]
        if not is_live:
            cmd.extend([
                "--demuxer-lavf-analyzeduration=0.8",
                "--demuxer-lavf-probesize=393216",
                "--stream-lavf-o=reconnect=1,reconnect_streamed=1,reconnect_delay_max=2",
            ])
        if start_paused and not is_live:
            cmd.append("--pause=yes")
        if drc_enabled:
            cmd.append("--af=dynaudnorm")
        drm_key_hex = "" if is_unplayable_drm_link(link) else decode_drm_key_hex(link.get("key") or "")
        lavf_opts = []
        if is_live:
            lavf_opts.append("http_persistent=0")
        if drm_key_hex:
            lavf_opts.append(f"decryption_key={drm_key_hex}")
        if lavf_opts:
            cmd.append(f"--demuxer-lavf-o={','.join(lavf_opts)}")
        if start_pos and start_pos > 3 and not is_live:
            cmd.append(f"--start={int(start_pos)}")
        if referer:
            cmd.append(f"--referrer={referer}")
        if ua:
            cmd.append(f"--user-agent={ua}")
        for k, v in headers.items():
            if k.lower() != "referer" and v is not None:
                line = f"{k}: {v}"
                b_len = len(line.encode("utf-8"))
                cmd.append(f"--http-header-fields-add=%{b_len}%{line}")

        pref_lang = (self.db.get_setting("sub_lang", "en") or "en").strip().lower()
        cmd.append(f"--slang={','.join(sub_slang_list(pref_lang))}")
        for sub in self._subtitles:
            if sub.get("url"):
                cmd.append(f"--sub-file={sub['url']}")
        if self._active_sub_idx > 0 and self._subtitles:
            cmd.append(f"--sid={min(self._active_sub_idx, len(self._subtitles))}")
        else:
            cmd.append("--sid=auto")

        if not external:
            if not self.video_area.get_realized():
                self.video_area.realize()
            win = self.video_area.get_window()
            if win and hasattr(win, "get_xid") and win.get_xid():
                cmd.append(f"--wid={win.get_xid()}")
                cmd.append("--osc=no")

        def _mpv_pdeath():
            try:
                ctypes.CDLL("libc.so.6").prctl(1, signal.SIGTERM)
            except Exception:
                pass

        cmd.append(url)
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            preexec_fn=_mpv_pdeath,
        )
        self._paused = bool(start_paused and not is_live)
        self._update_play_icon()
        self._wake_controls()

        self._stop_ipc.clear()
        while not self._ipc_out_q.empty():
            try:
                self._ipc_out_q.get_nowait()
            except Exception:
                break
        self._ipc_thread = threading.Thread(target=self._ipc_reader_loop, args=(gen,), daemon=True)
        self._ipc_thread.start()
        threading.Thread(target=self._ipc_writer_loop, args=(gen,), daemon=True).start()

        self._remove_ui_timer()
        self._ui_timer = GLib.timeout_add(250, self._refresh_ui_tick)

    def _remove_ui_timer(self):
        tid = self._ui_timer
        self._ui_timer = None
        if tid:
            try:
                if GLib.MainContext.default().find_source_by_id(tid) is not None:
                    GLib.source_remove(tid)
            except Exception:
                pass

    def _ipc_send(self, command, request_id: int = None):
        if request_id is not None:
            self._ipc_out_q.put({"command": command, "request_id": int(request_id)})
        else:
            self._ipc_out_q.put(command)

    def _ipc_writer_loop(self, gen: int):
        while not self._stop_ipc.is_set() and gen == self._playback_gen:
            try:
                item = self._ipc_out_q.get(timeout=0.25)
            except queue.Empty:
                continue
            with self._sock_lock:
                if not self._sock:
                    continue
                try:
                    msg = item if isinstance(item, dict) else {"command": item}
                    payload = json.dumps(msg) + "\n"
                    self._sock.sendall(payload.encode("utf-8"))
                except Exception:
                    pass

    def _ipc_reader_loop(self, gen: int):
        sock = None
        for _ in range(80):
            if self._stop_ipc.is_set() or gen != self._playback_gen:
                return
            if os.path.exists(MPV_SOCK):
                cand = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                cand.settimeout(0.5)
                try:
                    cand.connect(MPV_SOCK)
                    sock = cand
                    break
                except OSError:
                    cand.close()
            time.sleep(0.05)

        if sock is None or self._stop_ipc.is_set():
            return

        with self._sock_lock:
            if gen != self._playback_gen or self._stop_ipc.is_set():
                sock.close()
                return
            self._sock = sock
            try:
                for cmd in (
                    {"command": ["observe_property", 1, "time-pos"]},
                    {"command": ["observe_property", 2, "duration"]},
                    {"command": ["observe_property", 3, "pause"]},
                    {"command": ["observe_property", 4, "demuxer-cache-duration"]},
                    {"command": ["observe_property", 5, "chapter-list"]},
                    {"command": ["observe_property", 6, "eof-reached"]},
                    {"command": ["observe_property", 7, "track-list"]},
                    {"command": ["observe_property", 8, "seeking"]},
                ):
                    sock.sendall((json.dumps(cmd) + "\n").encode("utf-8"))
            except Exception:
                pass

        buf = ""
        while not self._stop_ipc.is_set() and gen == self._playback_gen:
            try:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf += chunk.decode("utf-8", errors="ignore")
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if obj.get("request_id") and int(obj.get("request_id")) == self._seek_seq:
                        self._seek_acked = True
                        if not self._mpv_seeking:
                            self._awaiting_seek_restart = False
                            self._seek_lock_until = min(self._seek_lock_until, time.time() + 0.15)
                        continue
                    evt = obj.get("event")
                    if evt == "playback-restart":
                        if self._seek_acked and not self._mpv_seeking:
                            self._awaiting_seek_restart = False
                            self._seek_lock_until = min(self._seek_lock_until, time.time() + 0.15)
                        continue
                    if evt == "property-change":
                        name = obj.get("name")
                        data = obj.get("data")
                        if name == "seeking" and data is not None:
                            is_s = bool(data)
                            self._mpv_seeking = is_s
                            if not is_s and self._seek_acked:
                                self._awaiting_seek_restart = False
                                self._seek_lock_until = min(self._seek_lock_until, time.time() + 0.15)
                        elif name == "time-pos" and data is not None:
                            pos_val = float(data)
                            if self._duration > 0:
                                pos_val = min(self._duration, max(0.0, pos_val))
                            now_ts = time.time()
                            recent_seek = (now_ts - self._last_seek_ts) < 3.5
                            far_stale = recent_seek and abs(pos_val - self._seek_target_pos) > 8.0
                            if not self._seeking and not self._mpv_seeking and not self._awaiting_seek_restart and now_ts >= self._seek_lock_until and not far_stale:
                                self._position = pos_val
                            if pos_val > (self._resume_pos + 0.2 if self._resume_pos > 3 else 0.2):
                                self._got_headers = True
                                self._got_media = True
                        elif name == "duration" and data is not None:
                            old_d = self._duration
                            new_d = float(data)
                            now_ts = time.time()
                            settled_creep = (
                                old_d > 120.0
                                and self._got_media
                                and (now_ts - self._launch_time) > 4.0
                                and abs(new_d - old_d) <= 120.0
                            )
                            near_end_creep = (
                                old_d > 60.0
                                and new_d > old_d
                                and (new_d - old_d) <= 45.0
                                and (self._seeking or self._mpv_seeking or self._position >= old_d - 45.0 or (now_ts - self._last_seek_ts) < 6.0)
                            )
                            if not settled_creep and not near_end_creep:
                                self._duration = new_d
                                if self._duration > 0:
                                    self._got_headers = True
                                    if abs(self._duration - old_d) > 2.0:
                                        self._fallback_outro_range = None
                                        GLib.idle_add(lambda: self.seek_scale.queue_draw() or False)
                        elif name == "demuxer-cache-duration" and data is not None:
                            if float(data) > 0:
                                self._got_headers = True
                        elif name == "pause" and data is not None:
                            self._paused = bool(data)
                        elif name == "chapter-list" and isinstance(data, list):
                            self._parse_mpv_chapters(data)
                        elif name == "track-list" and isinstance(data, list):
                            sub_tracks = [t for t in data if isinstance(t, dict) and t.get("type") == "sub"]
                            audio_tracks = [t for t in data if isinstance(t, dict) and t.get("type") == "audio"]
                            self._mpv_sub_tracks = sub_tracks
                            self._mpv_audio_tracks = audio_tracks
                            for atr in audio_tracks:
                                if atr.get("selected") and atr.get("id") is not None:
                                    self._active_audio_id = int(atr["id"])
                                    break
                            self._sync_preferred_sub_from_tracks(sub_tracks)
                        elif name == "eof-reached" and data is True and not self._eof_handled:
                            if (
                                self._got_media
                                and self._duration > 10.0
                                and self._position >= (self._duration - 18.0)
                                and not self._is_live
                                and self._meta.get("has_next_ep")
                                and self.db.get_setting("autoplay_next", "1") == "1"
                            ):
                                self._eof_handled = True
                                GLib.idle_add(lambda g=gen: (g == self._playback_gen) and self._nav_ep(1) and False)
                            elif self._got_media and self._duration > 10.0 and self._position >= (self._duration - 18.0):
                                self._paused = True
                                self._position = self._duration
                                GLib.idle_add(self._update_play_icon)
            except socket.timeout:
                continue
            except Exception:
                break

        with self._sock_lock:
            if self._sock is sock:
                self._sock = None
            try:
                sock.close()
            except Exception:
                pass

    def _check_pointer_motion(self):
        win = self.get_window()
        if not win:
            return
        display = win.get_display()
        seat = display.get_default_seat()
        if not seat:
            return
        pointer = seat.get_pointer()
        if not pointer:
            return
        _scr, px, py = pointer.get_position()
        pos = (px, py)
        if self._last_pointer is None:
            self._last_pointer = pos
            return
        if pos != self._last_pointer:
            self._last_pointer = pos
            self._wake_controls()

    def _refresh_ui_tick(self):
        if not self._proc or self._proc.poll() is not None:
            self._ui_timer = None
            if not self._got_media and self._current_link_idx + 1 < len(self._links):
                GLib.idle_add(lambda: self._try_next_source("Source failed, trying next...") or False)
            elif not self._got_media and self._links:
                cur = self._links[min(self._current_link_idx, len(self._links) - 1)]
                msg = "DRM stream failed (unsupported by system mpv)" if cur.get("isDrm") else "Source failed to play"
                GLib.idle_add(lambda m=msg: self._show_hud(m, 4.5) or False)
            return False

        self._check_pointer_motion()
        now = time.time()
        elapsed = now - self._launch_time
        if not self._got_media:
            if elapsed >= 1.5 and now > self._hud_until:
                sec_wait = int(elapsed)
                src_name = self._format_link_label(self._links[self._current_link_idx]) if self._current_link_idx < len(self._links) else "stream"
                self.hud_lbl.set_text(f"Loading {src_name} ({sec_wait}s)...")
                self.hud_lbl.show()
                self._wake_controls()
        elif self.hud_lbl.get_visible() and now > self._hud_until:
            self.hud_lbl.hide()

        idle_limit = 2.0 if self._locked else 2.6
        if now - self._last_activity >= idle_limit:
            self._hide_controls()

        if self._got_media and not self._prefetched_next and not self._is_live:
            self._prefetched_next = True
            if self.on_prefetch_next:
                try:
                    self.on_prefetch_next()
                except Exception:
                    pass

        if self._is_live:
            self.pos_lbl.set_text("● LIVE")
            self.dur_lbl.set_text("Live")
        else:
            if self._duration > 0:
                if not self._skip_lookup_done:
                    self._skip_lookup_done = True
                    self._start_skip_lookup()
                self.dur_lbl.set_text(fmt_time(self._duration))
            if not self._seeking and not self._mpv_seeking and not self._awaiting_seek_restart and time.time() >= self._seek_lock_until:
                self.pos_lbl.set_text(fmt_time(self._position))
                if self._duration > 0:
                    self._set_seek_slider(min(self._duration, max(0.0, self._position)), upper=self._duration)
        self._update_skip_popup()
        self._update_play_icon()

        if not self._is_live and now - self._last_save >= 5.0 and self._position > 2:
            self._save_progress()
            self._last_save = now
        if (
            not self._anilist_synced
            and self._got_media
            and not self._is_live
            and self._duration > 60.0
            and self._position >= self._duration * 0.80
        ):
            tok = (self.db.get_setting("anilist_token", "") or "").strip()
            if tok and self.db.get_setting("auto_sync_anilist", "1") == "1":
                self._anilist_synced = True
                meta_snap = dict(self._meta)
                threading.Thread(target=lambda: sync_episode_to_anilist(tok, meta_snap), daemon=True).start()
            else:
                self._anilist_synced = True
        return True

    def _save_progress(self):
        if self.db.get_setting("update_progress", "1") != "1":
            return
        if not self._meta.get("unique_url") or self._position <= 0:
            return
        self.db.save_watch_progress(
            unique_url=self._meta["unique_url"],
            episode_key=self._meta.get("episode_key") or "movie",
            title=self._meta.get("title") or "",
            episode_name=self._meta.get("episode_name") or "",
            season=self._meta.get("season"),
            episode=self._meta.get("episode"),
            position_sec=self._position,
            duration_sec=self._duration,
            api_name=self._meta.get("api_name") or "",
            url=self._meta.get("url") or "",
            poster_url=self._meta.get("poster_url") or "",
        )

    def _set_seek_slider(self, value: float, upper: float = None):
        self._seek_ignore_adj_cb = True
        try:
            if upper is not None and upper > 0:
                self.seek_adj.set_upper(upper)
            self.seek_adj.set_value(value)
        finally:
            self._seek_ignore_adj_cb = False

    def _remove_seek_debounce(self):
        sid = self._seek_debounce_id
        self._seek_debounce_id = 0
        if sid:
            try:
                if GLib.MainContext.default().find_source_by_id(sid) is not None:
                    GLib.source_remove(sid)
            except Exception:
                pass

    def _commit_seek(self, target: float):
        if self._is_live:
            return
        self._remove_seek_debounce()
        val = max(0.0, float(target))
        if self._duration > 5.0:
            val = min(self._duration - 2.0, val)
        elif self._duration > 0:
            val = min(self._duration, val)
        self._position = val
        self._seek_seq += 1
        seq = self._seek_seq
        self._seek_acked = False
        self._seek_target_pos = val
        self._last_seek_ts = time.time()
        self._awaiting_seek_restart = True
        self._seek_lock_until = self._last_seek_ts + 4.0
        self.pos_lbl.set_text(fmt_time(val))
        if self._duration > 0:
            self._set_seek_slider(val, upper=self._duration)
        self._ipc_send(["seek", round(val, 2), "absolute+exact"], request_id=seq)
        self._update_skip_popup()
        self._wake_controls()

    def toggle_pause(self):
        self._paused = not self._paused
        self._update_play_icon()
        self._ipc_send(["cycle", "pause"])

    def seek_relative(self, delta: int):
        if self._is_live:
            return
        self._commit_seek(self._position + delta)

    def _seek_pos_from_event(self, widget, event_x: float) -> float:
        dur = self._duration if self._duration > 0 else self.seek_adj.get_upper()
        try:
            rng = widget.get_range_rect()
            pad = 6.0
            rx = rng.x + pad
            rw = max(1.0, rng.width - 2.0 * pad)
        except Exception:
            alloc = widget.get_allocation()
            rx = 8.0
            rw = max(1.0, alloc.width - 16.0)
        frac = max(0.0, min(1.0, (float(event_x) - rx) / rw))
        val = frac * dur
        if dur > 5.0:
            val = min(dur - 2.0, val)
        return max(0.0, val)

    def _on_seek_start(self, widget, event):
        if self._is_live:
            return True
        if event.button != 1:
            return False
        self._seeking = True
        widget.grab_add()
        self._remove_seek_debounce()
        val = self._seek_pos_from_event(widget, event.x)
        self._set_seek_slider(val, upper=self._duration if self._duration > 0 else None)
        self.pos_lbl.set_text(fmt_time(val))
        self._wake_controls()
        return True

    def _on_seek_grab_broken(self, widget, _event):
        if self._seeking:
            self._seeking = False
            try:
                widget.grab_remove()
            except Exception:
                pass
        return False

    def _on_seek_motion(self, widget, event):
        if not self._seeking or self._is_live:
            return False
        val = self._seek_pos_from_event(widget, event.x)
        self._set_seek_slider(val, upper=self._duration if self._duration > 0 else None)
        self.pos_lbl.set_text(fmt_time(val))
        self._wake_controls()
        return True

    def _on_seek_value_changed(self, _scale):
        if self._seek_ignore_adj_cb or self._is_live or self._seeking:
            return
        val = self.seek_adj.get_value()
        self.pos_lbl.set_text(fmt_time(val))

    def _on_seek_scroll(self, _widget, event):
        if self._is_live:
            return True
        step = -5.0 if event.direction == Gdk.ScrollDirection.DOWN or (event.direction == Gdk.ScrollDirection.SMOOTH and event.delta_y > 0) else 5.0
        base = self._seek_target_pos if (time.time() - self._last_seek_ts < 0.8) else self._position
        val = max(0.0, base + step)
        if self._duration > 5.0:
            val = min(self._duration - 2.0, val)
        self._set_seek_slider(val, upper=self._duration if self._duration > 0 else None)
        self.pos_lbl.set_text(fmt_time(val))
        self._remove_seek_debounce()
        def fire(v=val):
            self._seek_debounce_id = 0
            self._commit_seek(v)
            return False
        self._seek_debounce_id = GLib.timeout_add(110, fire)
        return True

    def _on_seek_end(self, widget, event):
        if self._is_live:
            return True
        if not self._seeking:
            return False
        try:
            widget.grab_remove()
        except Exception:
            pass
        val = self._seek_pos_from_event(widget, event.x)
        self._seeking = False
        self._commit_seek(val)
        return True

    def _make_player_menu(self, anchor_widget, title: str):
        menu = Gtk.Menu()
        menu.get_style_context().add_class("cs-menu")
        if title:
            hdr = Gtk.MenuItem(label=title)
            hdr.set_sensitive(False)
            hdr.get_style_context().add_class("cs-menu-hdr")
            menu.append(hdr)
            menu.append(Gtk.SeparatorMenuItem())
        self._active_menu = menu
        self._popover_open = True
        self._wake_controls()

        def on_closed(*_):
            if self._active_menu is menu:
                self._active_menu = None
            self._popover_open = False
            self._wake_controls()

        menu.connect("deactivate", on_closed)
        return menu

    def _popup_player_menu(self, menu: Gtk.Menu, anchor_widget: Gtk.Widget):
        menu.show_all()
        menu.popup_at_widget(anchor_widget, Gdk.Gravity.NORTH_EAST, Gdk.Gravity.SOUTH_EAST, None)

    def _add_menu_choice(self, menu: Gtk.Menu, label: str, active: bool, callback, css_class: str = None):
        prefix = "✓  " if active else "     "
        item = Gtk.MenuItem(label=f"{prefix}{label}")
        if active:
            item.get_style_context().add_class("cs-menu-item-active")
        if css_class:
            item.get_style_context().add_class(css_class)
        item.connect("activate", lambda *_: callback())
        menu.append(item)

    def _open_ratio_popover(self):
        menu = self._make_player_menu(self.ratio_btn, "Aspect Ratio")
        for idx, (label, aspect, panscan, unscaled) in enumerate(ASPECT_MODES):
            def pick(i=idx, nm=label, asp=aspect, ps=panscan, uns=unscaled):
                self._aspect_idx = i
                self.ratio_lbl.set_text(nm)
                self._show_hud(f"Ratio: {nm}")
                self._ipc_send(["set_property", "video-aspect-override", asp])
                self._ipc_send(["set_property", "panscan", ps])
                self._ipc_send(["set_property", "video-unscaled", uns])

            self._add_menu_choice(menu, label, idx == self._aspect_idx, pick)
        self._popup_player_menu(menu, self.ratio_btn)

    def _open_speed_popover(self):
        menu = self._make_player_menu(self.speed_btn, "Playback Speed")
        for sp in (0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0):
            txt = f"{sp:g}x" if sp != 1.0 else "1.0x"

            def pick_sp(val=sp, label=txt):
                self._speed = val
                self.speed_lbl.set_text(label)
                self._show_hud(f"Speed {label}")
                self._ipc_send(["set_property", "speed", val])

            self._add_menu_choice(menu, txt, abs(self._speed - sp) < 0.01, pick_sp)
        self._popup_player_menu(menu, self.speed_btn)

    def _open_source_popover(self):
        if not self._links:
            return
        menu = self._make_player_menu(self.source_btn, f"Sources ({len(self._links)})")
        for idx, lk in enumerate(self._links):
            lbl_txt = self._format_link_label(lk)

            def pick(i=idx):
                if i != self._current_link_idx:
                    self._current_link_idx = i
                    self.source_lbl.set_text(self._format_link_label(self._links[i]))
                    self._launch_mpv(self._links[i], start_pos=self._position)

            self._add_menu_choice(menu, lbl_txt, idx == self._current_link_idx, pick)
        self._popup_player_menu(menu, self.source_btn)

    def _sync_preferred_sub_from_tracks(self, sub_tracks: list):
        if not sub_tracks or self._user_picked_sub:
            return
        pref_lang = (self.db.get_setting("sub_lang", "en") or "en").strip().lower()
        # 1. If a preferred external subtitle was chosen, map its exact mpv sid (embedded tracks shift sids)
        if 1 <= self._active_sub_idx <= len(self._subtitles):
            target_url = self._subtitles[self._active_sub_idx - 1].get("url")
            if target_url:
                for tr in sub_tracks:
                    if tr.get("external-filename") == target_url and tr.get("id") is not None:
                        if not tr.get("selected"):
                            self._ipc_send(["set_property", "sid", int(tr["id"])])
                        return
        # 2. Check embedded/loaded tracks for preferred language match
        for tr in sub_tracks:
            lang_txt = " ".join(str(x) for x in (tr.get("lang") or "", tr.get("title") or "") if x)
            if sub_lang_matches(lang_txt, pref_lang) and tr.get("id") is not None:
                if not tr.get("selected"):
                    self._ipc_send(["set_property", "sid", int(tr["id"])])
                return
        # 3. Avoid showing a wrong-language track if all labeled tracks explicitly use other languages
        labeled = [tr for tr in sub_tracks if (tr.get("lang") or "").strip().lower() not in ("", "und", "unk")]
        if labeled and len(labeled) == len(sub_tracks):
            if any(tr.get("selected") for tr in sub_tracks):
                self._ipc_send(["set_property", "sid", "no"])

    def _open_sub_popover(self):
        menu = self._make_player_menu(self.sub_btn, f"Subtitles ({len(self._subtitles)})")
        # Pinned top controls so OpenSubtitles & Sync never hide under 30+ language tracks
        self._add_menu_choice(menu, "Subtitles Off", self._active_sub_idx == 0, lambda: self._select_sub(0, "Off"))

        sync_item = Gtk.MenuItem(label=f"Subtitle Sync ({self._sub_delay:+.1f}s)")
        sync_sub = Gtk.Menu()
        sync_sub.get_style_context().add_class("cs-menu")
        for lbl_d, delta_d in (("Delay -0.5s (Earlier)", -0.5), ("Delay +0.5s (Later)", 0.5), ("Reset Sync (0s)", None)):
            d_item = Gtk.MenuItem(label=lbl_d)
            d_item.connect("activate", lambda *_, dd=delta_d: self._adjust_sub_delay(dd))
            sync_sub.append(d_item)
        sync_sub.show_all()
        sync_item.set_submenu(sync_sub)
        menu.append(sync_item)

        os_item = Gtk.MenuItem(label="Search OpenSubtitles...")
        os_item.get_style_context().add_class("cs-menu-primary")
        os_item.connect("activate", lambda *_: self._open_subtitle_dialog())
        menu.append(os_item)

        ext_sid_by_url = {
            tr.get("external-filename"): int(tr["id"])
            for tr in (self._mpv_sub_tracks or [])
            if tr.get("external") and tr.get("external-filename") and tr.get("id") is not None
        }
        embedded = [tr for tr in (self._mpv_sub_tracks or []) if not tr.get("external") and tr.get("id") is not None]
        pref_lang = (self.db.get_setting("sub_lang", "en") or "en").strip().lower()

        pref_subs = []
        other_subs = []
        for idx, sub in enumerate(self._subtitles, start=1):
            lang = sub.get("lang") or f"Sub {idx}"
            real_sid = ext_sid_by_url.get(sub.get("url"), idx + len(embedded))
            entry = (idx, lang, real_sid)
            if sub_lang_matches(lang, pref_lang):
                pref_subs.append(entry)
            else:
                other_subs.append(entry)

        if embedded or pref_subs or other_subs:
            menu.append(Gtk.SeparatorMenuItem())

        for tr in embedded:
            tid = int(tr["id"])
            lbl = tr.get("title") or tr.get("lang") or f"Embedded Track {tid}"
            self._add_menu_choice(
                menu,
                f"{lbl} (Embedded)",
                self._active_sub_idx == -tid or (self._active_sub_idx == 0 and bool(tr.get("selected"))),
                lambda s=tid, l=lbl: self._select_sub(-s, l, mpv_sid=s),
            )

        for idx, lang, real_sid in pref_subs:
            self._add_menu_choice(
                menu,
                lang,
                self._active_sub_idx == idx,
                lambda i=idx, l=lang, s=real_sid: self._select_sub(i, l, mpv_sid=s),
            )

        if len(other_subs) > 10:
            more_item = Gtk.MenuItem(label=f"More Languages ({len(other_subs)})")
            more_sub = Gtk.Menu()
            more_sub.get_style_context().add_class("cs-menu")
            for idx, lang, real_sid in other_subs:
                self._add_menu_choice(
                    more_sub,
                    lang,
                    self._active_sub_idx == idx,
                    lambda i=idx, l=lang, s=real_sid: self._select_sub(i, l, mpv_sid=s),
                )
            more_sub.show_all()
            more_item.set_submenu(more_sub)
            menu.append(more_item)
        else:
            for idx, lang, real_sid in other_subs:
                self._add_menu_choice(
                    menu,
                    lang,
                    self._active_sub_idx == idx,
                    lambda i=idx, l=lang, s=real_sid: self._select_sub(i, l, mpv_sid=s),
                )

        self._popup_player_menu(menu, self.sub_btn)

    def _adjust_sub_delay(self, delta: float):
        if delta is None:
            self._sub_delay = 0.0
            self._ipc_send(["set_property", "sub-delay", 0.0])
        else:
            self._sub_delay = round(self._sub_delay + float(delta), 2)
            self._ipc_send(["set_property", "sub-delay", self._sub_delay])
        self._show_hud(f"Sub Sync: {self._sub_delay:+.1f}s")

    def _select_sub(self, idx: int, label: str, mpv_sid: int = None):
        self._user_picked_sub = True
        self._active_sub_idx = idx
        self._show_hud(f"Sub: {label}")
        if idx == 0:
            self._ipc_send(["set_property", "sid", "no"])
        else:
            self._ipc_send(["set_property", "sid", int(mpv_sid if mpv_sid is not None else abs(idx))])

    def _toggle_subtitles_quick(self):
        if self._active_sub_idx != 0:
            self._select_sub(0, "Off")
            return
        pref_lang = (self.db.get_setting("sub_lang", "en") or "en").strip().lower()
        idx = pick_preferred_sub_idx(self._subtitles, pref_lang)
        if idx > 0:
            lbl = self._subtitles[idx - 1].get("lang") or "Sub"
            self._select_sub(idx, lbl)
        elif self._subtitles:
            lbl = self._subtitles[0].get("lang") or "Sub 1"
            self._select_sub(1, lbl)
        elif self._mpv_sub_tracks:
            tid = int(self._mpv_sub_tracks[0]["id"])
            lbl = self._mpv_sub_tracks[0].get("title") or self._mpv_sub_tracks[0].get("lang") or f"Track {tid}"
            self._select_sub(-tid, lbl, mpv_sid=tid)
        else:
            self._show_hud("No subtitles")

    def _open_audio_popover(self):
        tracks = self._mpv_audio_tracks or []
        menu = self._make_player_menu(self.audio_btn, f"Audio ({len(tracks)})")
        if not tracks:
            self._add_menu_choice(menu, "Default Audio", True, lambda: None)
        else:
            for tr in tracks:
                if tr.get("id") is None:
                    continue
                tid = int(tr["id"])
                parts = [p for p in (tr.get("title") or "", (tr.get("lang") or "").upper()) if p]
                lbl = " • ".join(dict.fromkeys(parts)) or f"Audio Track {tid}"
                is_act = (self._active_audio_id == tid) or bool(tr.get("selected"))

                def pick(a_id=tid, a_lbl=lbl):
                    self._active_audio_id = a_id
                    self._ipc_send(["set_property", "aid", a_id])
                    self._show_hud(f"Audio: {a_lbl}")

                self._add_menu_choice(menu, lbl, is_act, pick)
        self._popup_player_menu(menu, self.audio_btn)

    def _cycle_audio_track(self):
        tracks = [t for t in (self._mpv_audio_tracks or []) if t.get("id") is not None]
        if len(tracks) <= 1:
            self._show_hud("Audio: Default")
            return
        ids = [int(t["id"]) for t in tracks]
        cur_i = ids.index(self._active_audio_id) if self._active_audio_id in ids else 0
        nxt_tr = tracks[(cur_i + 1) % len(tracks)]
        tid = int(nxt_tr["id"])
        lbl = nxt_tr.get("title") or (nxt_tr.get("lang") or "").upper() or f"Track {tid}"
        self._active_audio_id = tid
        self._ipc_send(["set_property", "aid", tid])
        self._show_hud(f"Audio: {lbl}")

    def _open_episode_popover(self):
        eps = self._meta.get("episodes") or []
        if not eps or not self.on_episode_select:
            return
        cur_idx = int(self._meta.get("current_ep_idx", 0))
        start_i = max(0, cur_idx - 15) if len(eps) > 35 else 0
        end_i = min(len(eps), start_i + 35) if len(eps) > 35 else len(eps)
        hdr_title = f"Episodes ({start_i + 1}-{end_i} of {len(eps)})" if len(eps) > 35 else f"Episodes ({len(eps)})"
        menu = self._make_player_menu(self.ep_btn, hdr_title)
        for ep in eps[start_i:end_i]:
            e_idx = int(ep["idx"])
            lbl = ep.get("label") or f"Episode {e_idx + 1}"

            def pick(i=e_idx):
                if i != cur_idx:
                    self._save_progress()
                    self.on_episode_select(i)

            self._add_menu_choice(menu, lbl, e_idx == cur_idx, pick)
        self._popup_player_menu(menu, self.ep_btn)

    def _toggle_fullscreen(self):
        top = self.get_toplevel()
        if isinstance(top, Gtk.Window) and top.get_window():
            if top.get_window().get_state() & Gdk.WindowState.FULLSCREEN:
                top.unfullscreen()
                self._update_fullscreen_icon(False)
            else:
                top.fullscreen()
                self._update_fullscreen_icon(True)

    def _nav_ep(self, delta: int):
        self._save_progress()
        if self.on_episode_nav:
            self.on_episode_nav(delta)

    def _handle_back(self):
        self.stop_playback()
        top = self.get_toplevel()
        if isinstance(top, Gtk.Window) and top.get_window() and (top.get_window().get_state() & Gdk.WindowState.FULLSCREEN):
            top.unfullscreen()
            self._update_fullscreen_icon(False)
        if self.on_back:
            self.on_back()

    def _open_subtitle_dialog(self):
        dlg = Gtk.Dialog(title="Search OpenSubtitles", transient_for=self.get_toplevel(), flags=0)
        dlg.add_button("Close", Gtk.ResponseType.CLOSE)
        dlg.set_default_size(520, 420)
        box = dlg.get_content_area()
        box.set_spacing(8)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(10)
        box.set_margin_end(10)

        row = Gtk.Box(spacing=6)
        q_entry = Gtk.Entry()
        q_entry.set_text(self._meta.get("title") or "")
        q_entry.get_style_context().add_class("cs-entry")
        lang_entry = Gtk.Entry()
        lang_entry.set_text(self.db.get_setting("sub_lang", "en"))
        lang_entry.set_width_chars(5)
        lang_entry.get_style_context().add_class("cs-entry")
        search_btn = Gtk.Button(label="Search")
        search_btn.get_style_context().add_class("cs-btn-primary")
        row.pack_start(q_entry, True, True, 0)
        row.pack_start(lang_entry, False, False, 0)
        row.pack_start(search_btn, False, False, 0)
        box.pack_start(row, False, False, 0)

        listbox = Gtk.ListBox()
        scroll = Gtk.ScrolledWindow()
        scroll.add(listbox)
        box.pack_start(scroll, True, True, 0)

        def do_search(*_):
            for ch in listbox.get_children():
                listbox.remove(ch)
            q = q_entry.get_text().strip()
            lg = lang_entry.get_text().strip() or "en"
            self.db.set_setting("sub_lang", lg)

            def worker():
                try:
                    items = search_opensubtitles(
                        q,
                        lang=lg,
                        season=self._meta.get("season"),
                        episode=self._meta.get("episode"),
                    )
                except Exception as exc:
                    items = [{"error": str(exc)}]

                def update():
                    for it in items[:25]:
                        if "error" in it:
                            listbox.add(Gtk.Label(label=f"Error: {it['error']}"))
                            continue
                        hb = Gtk.Box(spacing=8)
                        lbl = Gtk.Label(label=f"[{it['lang']}] {it['name']} ({it['downloads']} dl)")
                        lbl.set_xalign(0)
                        lbl.set_ellipsize(3)
                        btn = Gtk.Button(label="Load")
                        btn.connect("clicked", lambda *_, item=it: load_sub(item))
                        hb.pack_start(lbl, True, True, 4)
                        hb.pack_start(btn, False, False, 4)
                        listbox.add(hb)
                    listbox.show_all()

                GLib.idle_add(update)

            threading.Thread(target=worker, daemon=True).start()

        def load_sub(item):
            dest = os.path.join(SUBS_DIR, f"os_{item['id']}.srt")

            def worker():
                try:
                    path = download_opensubtitle(item["id"], dest)
                    GLib.idle_add(lambda: self._attach_subtitle_file(path, item["lang"]))
                except Exception as exc:
                    print(f"[subs] download failed: {exc}")

            threading.Thread(target=worker, daemon=True).start()
            dlg.response(Gtk.ResponseType.CLOSE)

        search_btn.connect("clicked", do_search)
        dlg.show_all()
        do_search()
        dlg.run()
        dlg.destroy()

    def _attach_subtitle_file(self, path: str, lang: str):
        self._user_picked_sub = True
        self._ipc_send(["sub-add", path, "select", lang])
        self._subtitles.append({"lang": lang, "url": path})
        self._active_sub_idx = len(self._subtitles)
        self._show_hud(f"Sub: {lang}")

    def _kill_mpv(self):
        self._stop_ipc.set()
        self._remove_ui_timer()
        if getattr(self, "_seeking", False) and hasattr(self, "seek_scale"):
            self._seeking = False
            try:
                self.seek_scale.grab_remove()
            except Exception:
                pass
        with self._sock_lock:
            if self._sock:
                try:
                    self._sock.close()
                except Exception:
                    pass
                self._sock = None
        if self._proc and self._proc.poll() is None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=1.5)
            except Exception:
                self._proc.kill()
        self._proc = None

    def stop_playback(self):
        self._save_progress()
        self._kill_mpv()
