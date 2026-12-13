#!/usr/bin/env python3
import ctypes
import hashlib
import json
import math
import os
import random
import shutil
import subprocess
import threading
import time
import urllib.parse
import webbrowser
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed

try:
    ctypes.CDLL("libX11.so.6").XInitThreads()
except Exception:
    pass

import cairo
import gi
import requests

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk, Pango

from datetime import datetime
from bridge_client import BridgeClient
from db import AppDB, BACKUPS_DIR, DATA_DIR, DOWNLOADS_DIR
from downloader import DownloadManager, sanitize_filename
from player import MpvPlayerBox, fmt_time, is_unplayable_drm_link, sub_lang_matches
from trackers import anilist_user_list, anilist_viewer, enrich_media_metadata, fetch_search_suggestions, search_anilist

MEDIA_TYPE_DISPLAY = {
    "TvSeries": "Series",
    "Movie": "Movie",
    "Anime": "Anime",
    "AnimeMovie": "Anime Movie",
    "AsianDrama": "Asian Drama",
    "OVA": "OVA",
    "Cartoon": "Cartoon",
    "Documentary": "Documentary",
    "Live": "Live",
    "Torrent": "Torrent",
}


def format_episode_date(raw) -> str:
    """Format episode air date (unix ms, unix s, or ISO string) as 'DD Mon YYYY'."""
    if raw is None or raw == "":
        return ""
    try:
        if isinstance(raw, (int, float)):
            if raw <= 0:
                return ""
            ts = raw / 1000.0 if raw > 1e11 else float(raw)
            return datetime.fromtimestamp(ts).strftime("%d %b %Y")
        s = str(raw).strip()
        if s.isdigit():
            val = int(s)
            ts = val / 1000.0 if val > 1e11 else float(val)
            return datetime.fromtimestamp(ts).strftime("%d %b %Y")
        for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d-%m-%Y"):
            try:
                return datetime.strptime(s[:10], fmt).strftime("%d %b %Y")
            except ValueError:
                continue
        return datetime.fromisoformat(s.replace("Z", "+00:00")[:19]).strftime("%d %b %Y")
    except Exception:
        return ""

APP_VERSION = "1.0.2"
GITHUB_REPO_SLUG = "The-Kavya/Cloudstream-Linux"


def _parse_semver(tag: str) -> tuple:
    parts = []
    for seg in (tag or "").strip().lstrip("vV").split("."):
        digits = "".join(ch for ch in seg if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
POSTER_DIR = os.path.join(DATA_DIR, "posters")
CSS_PATH = os.path.join(BASE_DIR, "ui", "style.css")
os.makedirs(POSTER_DIR, exist_ok=True)

WATCH_TYPE_LABELS = [
    (0, "Watching"),
    (1, "Completed"),
    (2, "On Hold"),
    (3, "Dropped"),
    (4, "Plan to Watch"),
    (5, "Not in Library"),
]

ANILIST_CLIENT_ID = "8882"


class PosterLoader:
    """Low-RAM async poster loader with disk cache + bounded LRU memory cache."""

    def __init__(self, max_mem: int = 160):
        self._cache = OrderedDict()
        self._max_mem = max_mem
        self._lock = threading.Lock()
        self._inflight = {}
        self._pool = ThreadPoolExecutor(max_workers=8)
        self._http = requests.Session()

    @staticmethod
    def _normalize_url(url: str) -> str:
        u = (url or "").strip()
        if u.startswith("//"):
            u = "https:" + u
        return u

    def load_into(self, image_widget: Gtk.Image, url: str, width: int = 148, height: int = 212, headers: dict = None, cover: bool = False, radius: int = 9):
        self.load_pixbuf(
            url,
            lambda pb, w=image_widget: self._apply_if_alive(w, pb),
            width=width,
            height=height,
            headers=headers,
            cover=cover,
            radius=radius,
        )

    def load_pixbuf(self, url: str, on_ready, width: int = 148, height: int = 212, headers: dict = None, cover: bool = False, radius: int = 0):
        norm = self._normalize_url(url)
        if not norm or not norm.startswith(("http://", "https://")):
            return
        mode = f"{'c' if cover else 'f'}{radius}"
        key = f"{mode}:{norm}:{width}x{height}"
        with self._lock:
            pb = self._cache.get(key)
            if pb is not None:
                self._cache.move_to_end(key)
                on_ready(pb)
                return
            waiters = self._inflight.get(key)
            if waiters is not None:
                waiters.append(on_ready)
                return
            self._inflight[key] = [on_ready]

        h = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:24]
        disk_path = os.path.join(POSTER_DIR, f"{h}.img")

        def deliver_from_disk():
            pb = None
            try:
                if os.path.exists(disk_path) and os.path.getsize(disk_path) > 0:
                    pb = self._make_pixbuf(disk_path, width, height, cover, radius)
            except Exception:
                try:
                    os.remove(disk_path)
                except Exception:
                    pass
                pb = None
            with self._lock:
                if pb is not None:
                    self._cache[key] = pb
                    while len(self._cache) > self._max_mem:
                        self._cache.popitem(last=False)
                callbacks = self._inflight.pop(key, [])
            if pb is not None and callbacks:
                for cb in callbacks:
                    try:
                        cb(pb)
                    except Exception:
                        pass
            return False

        if os.path.exists(disk_path) and os.path.getsize(disk_path) > 0:
            GLib.idle_add(deliver_from_disk)
            return

        def work():
            ok = False
            try:
                hdrs = {
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36",
                    "Accept": "image/avif,image/webp,image/png,image/jpeg,image/*,*/*;q=0.8",
                    **(headers or {}),
                }
                r = self._http.get(norm, headers=hdrs, timeout=14, allow_redirects=True)
                ctype = (r.headers.get("Content-Type") or "").lower()
                if r.ok and r.content and ("text/html" not in ctype):
                    tmp_p = f"{disk_path}.tmp"
                    with open(tmp_p, "wb") as f:
                        f.write(r.content)
                    os.replace(tmp_p, disk_path)
                    ok = True
            except Exception:
                ok = False
            if ok:
                GLib.idle_add(deliver_from_disk)
            else:
                with self._lock:
                    self._inflight.pop(key, None)

        self._pool.submit(work)

    @staticmethod
    def _round_pixbuf(pb: GdkPixbuf.Pixbuf, radius: int) -> GdkPixbuf.Pixbuf:
        if radius <= 0 or pb is None:
            return pb
        w, h = pb.get_width(), pb.get_height()
        r = float(min(radius, w // 2, h // 2))
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
        cr = cairo.Context(surf)
        cr.new_sub_path()
        cr.arc(w - r, r, r, -math.pi / 2, 0)
        cr.arc(w - r, h - r, r, 0, math.pi / 2)
        cr.arc(r, h - r, r, math.pi / 2, math.pi)
        cr.arc(r, r, r, math.pi, 3 * math.pi / 2)
        cr.close_path()
        cr.clip()
        Gdk.cairo_set_source_pixbuf(cr, pb, 0, 0)
        cr.paint()
        rounded = Gdk.pixbuf_get_from_surface(surf, 0, 0, w, h)
        return rounded if rounded is not None else pb

    @classmethod
    def _make_pixbuf(cls, path: str, width: int, height: int, cover: bool, radius: int = 0):
        if not cover:
            pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, width, height, True)
            return cls._round_pixbuf(pb, radius)
        raw = GdkPixbuf.Pixbuf.new_from_file(path)
        sw, sh = raw.get_width(), raw.get_height()
        scale = max(width / max(1, sw), height / max(1, sh))
        nw = max(width, int(round(sw * scale)))
        nh = max(height, int(round(sh * scale)))
        scaled = raw.scale_simple(nw, nh, GdkPixbuf.InterpType.BILINEAR)
        ox = max(0, (nw - width) // 2)
        oy = max(0, (nh - height) // 5)
        cropped = scaled.new_subpixbuf(ox, oy, min(width, nw - ox), min(height, nh - oy))
        return cls._round_pixbuf(cropped, radius)

    @staticmethod
    def _apply_if_alive(image_widget, pb):
        try:
            image_widget.set_from_pixbuf(pb)
        except Exception:
            pass
        return False


class CloudStreamWindow(Gtk.Window):
    def __init__(self):
        super().__init__(title="CloudStream Linux")
        self.set_default_size(1180, 760)
        self.db = AppDB()
        self.bridge = BridgeClient(self.db)
        self.posters = PosterLoader()
        self.downloader = DownloadManager(self.db, on_update=self._on_download_update)

        self.providers = []
        self.active_provider = self.db.get_setting("active_provider", "")
        self.search_provider = "All Providers"
        self._current_details = None
        self._current_episodes = []
        self._current_ep_idx = -1
        self._nav_buttons = {}
        self._nav_rows = []
        self._sidebar_collapsed = self.db.get_setting("sidebar_collapsed", "0") == "1"
        self._sidebar_width = 56 if self._sidebar_collapsed else 200
        self._sidebar_anim_id = 0
        self._previous_page = "home"
        self._home_cache = OrderedDict()
        self._home_section_cache = {}
        self._home_cat_idx = -1
        self._home_loaded_pages = 6
        self._details_cache = OrderedDict()
        self._links_prefetch = OrderedDict()
        self._prefetch_lock = threading.Lock()
        self._play_seq = 0

        self._load_css()
        self._build_layout()
        self.connect("delete-event", self._on_delete_event)
        self.connect("destroy", self._on_destroy)
        self.connect("key-press-event", self._on_window_key_press)
        self._apply_theme(
            self.db.get_setting("theme", "dark"),
            self.db.get_setting("accent", "blue"),
        )

        # Start bridge in background if plugins exist
        threading.Thread(target=self._startup_bridge, daemon=True).start()

    def _on_window_key_press(self, _widget, event):
        if self.root_stack.get_visible_child_name() == "player":
            return self.player_box.handle_key_press(event)
        return False

    def _load_css(self):
        provider = Gtk.CssProvider()
        if os.path.exists(CSS_PATH):
            provider.load_from_path(CSS_PATH)
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_USER
        )
        self._accent_css_provider = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), self._accent_css_provider, Gtk.STYLE_PROVIDER_PRIORITY_USER + 1
        )

    def _apply_theme(self, theme_name: str, accent_name: str = None):
        ctx = self.get_style_context()
        for cls in ("theme-amoled", "theme-dracula", "theme-silentblue"):
            ctx.remove_class(cls)
        if theme_name == "amoled":
            ctx.add_class("theme-amoled")
        elif theme_name == "dracula":
            ctx.add_class("theme-dracula")
        elif theme_name == "silentblue":
            ctx.add_class("theme-silentblue")

        if accent_name is None:
            accent_name = self.db.get_setting("accent", "blue")
        palettes = {
            "blue": ("#3d50fa", "#5264ff", "rgba(61, 80, 250, 0.16)", "#ffffff", "#7b8cff"),
            "cyan": ("#0ea5e9", "#38bdf8", "rgba(14, 165, 233, 0.16)", "#ffffff", "#7dd3fc"),
            "violet": ("#7c3aed", "#9061ff", "rgba(124, 58, 237, 0.16)", "#ffffff", "#c4b5fd"),
            "emerald": ("#10b981", "#34d399", "rgba(16, 185, 129, 0.16)", "#052e22", "#6ee7b7"),
            "rose": ("#e11d48", "#f43f5e", "rgba(225, 29, 72, 0.16)", "#ffffff", "#fda4af"),
        }
        pri, hov, soft, fg, light = palettes.get(accent_name, palettes["blue"])
        accent_css = f"""
        .cs-nav-active,
        .cs-btn-primary,
        .cs-cat-tab-active,
        .cs-pop-item-active,
        .cs-vlc-play,
        menu.cs-menu menuitem.cs-menu-item-active,
        progressbar progress,
        scale highlight {{
            background-color: {pri};
            border-color: {pri};
            color: {fg};
        }}
        .cs-nav-active:hover,
        .cs-btn-primary:hover,
        .cs-vlc-play:hover {{
            background-color: {hov};
        }}
        switch:checked {{
            background-color: {pri};
            border-color: {pri};
        }}
        switch:checked slider {{
            background-color: {fg};
        }}
        scale:hover slider {{
            background-color: {light};
        }}
        .cs-card:hover,
        .cs-ep-row:hover,
        .cs-ep-row-active,
        window.background entry.cs-entry:focus,
        window entry.cs-entry:focus,
        entry.cs-entry:focus,
        .cs-lib-pill:hover,
        .cs-provider-pill:hover,
        .cs-vlc-pill:hover,
        .cs-history-pill:hover,
        .cs-skip-pill,
        .cs-repo-card-active {{
            border-color: {pri};
        }}
        .cs-lib-pill-active,
        .cs-repo-card-active {{
            background-color: {soft};
            border-color: {pri};
        }}
        entry.cs-entry selection {{
            background-color: {pri};
            color: {fg};
        }}
        .cs-badge-dub,
        menu.cs-menu menuitem.cs-menu-primary {{
            color: {light};
        }}
        .cs-badge-dub {{
            background-color: {pri};
            color: {fg};
        }}
        window.background entry.cs-entry placeholder,
        window entry.cs-entry placeholder,
        window.background entry.cs-entry text placeholder,
        entry.cs-entry text placeholder,
        entry.cs-entry placeholder {{
            color: #848b9c;
            opacity: 1;
        }}
        window.background entry.cs-entry text,
        entry.cs-entry text {{
            color: #eef1f7;
        }}
        """
        self._accent_css_provider.load_from_data(accent_css.encode("utf-8"))

    def _build_layout(self):
        self.root_stack = Gtk.Stack()
        self.root_stack.set_transition_type(Gtk.StackTransitionType.NONE)
        self.add(self.root_stack)

        # Main shell (sidebar + content)
        shell = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        shell.get_style_context().add_class("cs-root")

        self.sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.sidebar.set_hexpand(False)
        self.sidebar.set_halign(Gtk.Align.START)
        self.sidebar.set_size_request(self._sidebar_width, -1)
        self.sidebar.get_style_context().add_class("cs-sidebar")

        self.sidebar_hdr = Gtk.Box(spacing=4)
        self.sidebar_hdr.set_hexpand(False)
        self.brand_lbl = Gtk.Label(label="CloudStream")
        self.brand_lbl.set_xalign(0)
        self.brand_lbl.set_no_show_all(True)
        self.brand_lbl.get_style_context().add_class("cs-brand")
        self.sidebar_hdr.pack_start(self.brand_lbl, True, True, 0)

        self.sidebar_toggle_icon = Gtk.Image()
        self.sidebar_toggle_btn = Gtk.Button()
        self.sidebar_toggle_btn.set_relief(Gtk.ReliefStyle.NONE)
        self.sidebar_toggle_btn.set_can_focus(False)
        self.sidebar_toggle_btn.set_hexpand(False)
        self.sidebar_toggle_btn.add(self.sidebar_toggle_icon)
        self.sidebar_toggle_btn.get_style_context().add_class("cs-sidebar-toggle")
        self.sidebar_toggle_btn.connect("clicked", lambda *_: self._toggle_sidebar())
        self.sidebar_hdr.pack_end(self.sidebar_toggle_btn, False, False, 0)
        self.sidebar.pack_start(self.sidebar_hdr, False, False, 4)

        nav_items = [
            ("home", "Home", "go-home-symbolic"),
            ("search", "Search", "system-search-symbolic"),
            ("library", "Library", "user-bookmarks-symbolic"),
            ("downloads", "Downloads", "folder-download-symbolic"),
            ("extensions", "Extensions", "application-x-addon-symbolic"),
            ("trackers", "Trackers", "starred-symbolic"),
            ("settings", "Settings", "preferences-system-symbolic"),
        ]
        for key, label, icon_name in nav_items:
            btn = Gtk.Button()
            btn.set_relief(Gtk.ReliefStyle.NONE)
            btn.set_can_focus(False)
            btn.set_hexpand(False)
            btn.set_tooltip_text(label)
            row = Gtk.Box(spacing=10)
            ic = Gtk.Image.new_from_icon_name(icon_name, Gtk.IconSize.MENU)
            lbl = Gtk.Label(label=label)
            lbl.set_xalign(0)
            lbl.set_no_show_all(True)
            row.pack_start(ic, False, False, 0)
            row.pack_start(lbl, True, True, 0)
            btn.add(row)
            btn.get_style_context().add_class("cs-nav-btn")
            btn.connect("clicked", lambda *_, k=key: self.show_page(k))
            self.sidebar.pack_start(btn, False, False, 0)
            self._nav_buttons[key] = btn
            self._nav_rows.append((btn, row, lbl))

        self.sidebar.pack_start(Gtk.Box(), True, True, 0)
        self.status_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.status_box.get_style_context().add_class("cs-status-pill")
        self.status_box.set_no_show_all(True)
        self.status_box.set_margin_start(2)
        self.status_box.set_margin_end(2)
        self.status_box.set_margin_bottom(4)
        st_dot = Gtk.Label(label="●")
        st_dot.get_style_context().add_class("cs-status-dot")
        st_dot.set_valign(Gtk.Align.CENTER)
        self.status_lbl = Gtk.Label(label="Ready")
        self.status_lbl.set_xalign(0)
        self.status_lbl.set_single_line_mode(True)
        self.status_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self.status_lbl.set_max_width_chars(20)
        self.status_lbl.get_style_context().add_class("cs-status-text")
        self.status_box.pack_start(st_dot, False, False, 0)
        self.status_box.pack_start(self.status_lbl, True, True, 0)
        self.status_box.set_tooltip_text("Ready")
        self.sidebar.pack_end(self.status_box, False, False, 4)

        self._apply_sidebar_state(animate=False)
        shell.pack_start(self.sidebar, False, False, 0)

        self.page_stack = Gtk.Stack()
        self.page_stack.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)
        self.page_stack.set_transition_duration(120)

        self.page_stack.add_named(self._build_home_page(), "home")
        self.page_stack.add_named(self._build_search_page(), "search")
        self.page_stack.add_named(self._build_library_page(), "library")
        self.page_stack.add_named(self._build_downloads_page(), "downloads")
        self.page_stack.add_named(self._build_extensions_page(), "extensions")
        self.page_stack.add_named(self._build_trackers_page(), "trackers")
        self.page_stack.add_named(self._build_settings_page(), "settings")
        self.page_stack.add_named(self._build_details_page(), "details")

        shell.pack_start(self.page_stack, True, True, 0)
        self.root_stack.add_named(shell, "shell")

        self.player_box = MpvPlayerBox(
            self.db,
            on_back=self._exit_player,
            on_episode_nav=self._player_episode_nav,
            on_prefetch_next=self._prefetch_next_episode,
            on_episode_select=self._play_episode_index,
        )
        self.root_stack.add_named(self.player_box, "player")
        self.show_page("home")

    def _update_sidebar_toggle_icon(self):
        icon_name = "claude-sidebar-closed.svg" if self._sidebar_collapsed else "claude-sidebar-open.svg"
        svg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons", icon_name)
        try:
            pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(svg_path, 18, 18, True)
            self.sidebar_toggle_icon.set_from_pixbuf(pb)
        except Exception:
            self.sidebar_toggle_icon.set_from_icon_name("open-menu-symbolic", Gtk.IconSize.MENU)

    def _toggle_sidebar(self):
        self._sidebar_collapsed = not self._sidebar_collapsed
        self.db.set_setting("sidebar_collapsed", "1" if self._sidebar_collapsed else "0")
        self._apply_sidebar_state(animate=True)

    def _apply_sidebar_state(self, animate: bool = False):
        collapsed = self._sidebar_collapsed
        sb_ctx = self.sidebar.get_style_context()
        target_w = 56 if collapsed else 200
        self._update_sidebar_toggle_icon()

        def apply_children(compact_mode: bool):
            if compact_mode:
                sb_ctx.remove_class("cs-sidebar")
                sb_ctx.add_class("cs-sidebar-compact")
                self.brand_lbl.hide()
                self.status_box.hide()
                self.sidebar_hdr.set_halign(Gtk.Align.CENTER)
                self.sidebar_toggle_btn.set_tooltip_text("Expand Sidebar")
                for btn, row, lbl in self._nav_rows:
                    lbl.hide()
                    row.set_halign(Gtk.Align.CENTER)
                    row.set_spacing(0)
                    ctx = btn.get_style_context()
                    ctx.remove_class("cs-nav-btn")
                    ctx.add_class("cs-nav-btn-compact")
            else:
                sb_ctx.remove_class("cs-sidebar-compact")
                sb_ctx.add_class("cs-sidebar")
                self.brand_lbl.show()
                self._apply_status_visibility()
                self.sidebar_hdr.set_halign(Gtk.Align.FILL)
                self.sidebar_toggle_btn.set_tooltip_text("Collapse Sidebar")
                for btn, row, lbl in self._nav_rows:
                    lbl.show()
                    row.set_halign(Gtk.Align.FILL)
                    row.set_spacing(10)
                    ctx = btn.get_style_context()
                    ctx.remove_class("cs-nav-btn-compact")
                    ctx.add_class("cs-nav-btn")

        if self._sidebar_anim_id:
            try:
                GLib.source_remove(self._sidebar_anim_id)
            except Exception:
                pass
            self._sidebar_anim_id = 0

        if not animate:
            self._sidebar_width = target_w
            apply_children(collapsed)
            self.sidebar.set_size_request(target_w, -1)
            return

        if collapsed:
            apply_children(True)
        else:
            sb_ctx.remove_class("cs-sidebar-compact")
            sb_ctx.add_class("cs-sidebar")

        start_w = self._sidebar_width
        steps = 8
        step = [0]
        labels_shown = [False]

        def tick():
            step[0] += 1
            t = step[0] / steps
            eased = 1.0 - (1.0 - t) ** 3
            cur_w = int(round(start_w + (target_w - start_w) * eased))
            self._sidebar_width = cur_w
            self.sidebar.set_size_request(cur_w, -1)
            if not collapsed and not labels_shown[0] and t >= 0.7:
                labels_shown[0] = True
                apply_children(False)
            if step[0] >= steps:
                self._sidebar_anim_id = 0
                self._sidebar_width = target_w
                self.sidebar.set_size_request(target_w, -1)
                apply_children(collapsed)
                return False
            return True

        self._sidebar_anim_id = GLib.timeout_add(16, tick)

    def _apply_status_visibility(self):
        if not hasattr(self, "status_box"):
            return
        want = (not self._sidebar_collapsed) and (self.db.get_setting("show_sidebar_status", "1") == "1")
        if want:
            for ch in self.status_box.get_children():
                ch.show()
            self.status_box.show()
        else:
            self.status_box.hide()

    def set_status(self, msg: str):
        clean = " ".join(str(msg or "").split())
        GLib.idle_add(
            lambda m=clean: (
                self.status_lbl.set_text(m),
                self.status_box.set_tooltip_text(m),
                self.sidebar_toggle_btn.set_tooltip_text(("Expand Sidebar • " if self._sidebar_collapsed else "Collapse Sidebar • ") + m),
            )
            and False
        )

    def _reset_idle_status(self):
        self.set_status(f"{len(self.providers)} provider(s) active" if self.providers else "Ready")

    def show_page(self, name: str):
        if name != "details":
            self._previous_page = name
        cur_st = (self.status_lbl.get_text() or "") if hasattr(self, "status_lbl") else ""
        if cur_st.startswith(("Playing ", "Found ", "No results ", "Extracting ")) and name != "details":
            self._reset_idle_status()
        for k, btn in self._nav_buttons.items():
            ctx = btn.get_style_context()
            if k == name:
                ctx.add_class("cs-nav-active")
            else:
                ctx.remove_class("cs-nav-active")
        self.page_stack.set_visible_child_name(name)
        if name == "library":
            self._refresh_library()
        elif name == "downloads":
            self._refresh_downloads()
        elif name == "extensions":
            self._refresh_installed_plugins_ui()
        elif name == "home":
            self._refresh_continue_watching_home()
        elif name == "search":
            self._refresh_search_history()

    def _startup_bridge(self):
        plugins = self.db.list_plugins(enabled_only=True)
        if not plugins:
            self.set_status("No plugins yet.\nOpen Extensions.")
            return
        self.set_status(f"Loading {len(plugins)} plugin(s)...")
        try:
            self.bridge.ensure_started()
            self._sync_providers()
            GLib.idle_add(self._load_home_feed)
            time.sleep(2.0)
            added = self.bridge.sync_added_repos()
            if added > 0:
                GLib.idle_add(self._refresh_installed_plugins_ui)
        except Exception as exc:
            self.set_status(f"Bridge error: {exc}")

    def _sync_providers(self):
        try:
            provs = self.bridge.call("list_providers", {}, timeout=15) or []
        except Exception:
            provs = []
        self.providers = provs

        def update_combos():
            if self.providers:
                if not any(p["name"] == self.active_provider for p in self.providers):
                    self.active_provider = self.providers[0]["name"]
            else:
                self.active_provider = ""
            self._update_home_provider_label()
            if self.search_provider != "All Providers" and not any(p["name"] == self.search_provider for p in self.providers):
                self.search_provider = "All Providers"
            self._rebuild_provider_chips()
            self.set_status(f"{len(self.providers)} provider(s) active")
            return False

        GLib.idle_add(update_combos)

    def _update_home_provider_label(self):
        prov = next((p for p in self.providers if p["name"] == self.active_provider), None)
        if prov:
            self.home_prov_lbl.set_text(prov["name"])
            lg = (prov.get("lang") or "").strip().upper()
            if lg:
                self.home_prov_lang.set_text(lg)
                self.home_prov_lang.set_no_show_all(False)
                self.home_prov_lang.show()
            else:
                self.home_prov_lang.hide()
            if hasattr(self, "home_search_entry"):
                self.home_search_entry.set_placeholder_text(f"Search in {prov['name']}...")
            self._home_cat_idx = -1
            self._home_loaded_pages = 4
            self._rebuild_home_cats()
        else:
            self.home_prov_lbl.set_text("No Provider")
            self.home_prov_lang.hide()
            if hasattr(self, "home_search_entry"):
                self.home_search_entry.set_placeholder_text("Search provider...")
            if hasattr(self, "home_cats_scroll"):
                self.home_cats_scroll.hide()

    def _rebuild_home_cats(self):
        if not hasattr(self, "home_cats_box"):
            return
        for ch in self.home_cats_box.get_children():
            self.home_cats_box.remove(ch)
        prov = next((p for p in self.providers if p["name"] == self.active_provider), None)
        pname = (prov or {}).get("name") or ""
        raw_pages = (prov or {}).get("mainPage") or []
        tabs = [(i, mp["name"].strip()) for i, mp in enumerate(raw_pages) if (mp.get("name") or "").strip()]
        if len(tabs) <= 1 and pname:
            single_secs = self._home_section_cache.get((pname, 0)) or []
            if len(single_secs) > 1:
                tabs = [(i, (sec.get("name") or f"Section {i + 1}").strip()) for i, sec in enumerate(single_secs)]
        if len(tabs) <= 1:
            self.home_cats_scroll.set_no_show_all(True)
            self.home_cats_scroll.hide()
            return
        self.home_cats_scroll.set_no_show_all(False)
        for idx, label in [(-1, "All")] + tabs:
            b = Gtk.Button(label=label)
            b.set_relief(Gtk.ReliefStyle.NONE)
            cls = "cs-cat-tab-active" if idx == self._home_cat_idx else "cs-cat-tab"
            b.get_style_context().add_class(cls)
            b.connect("clicked", lambda *_, i=idx: self._select_home_cat(i))
            self.home_cats_box.pack_start(b, False, False, 0)
        self.home_cats_scroll.show_all()

    def _select_home_cat(self, cat_idx: int):
        self._home_cat_idx = cat_idx
        self._home_loaded_pages = 6
        self._rebuild_home_cats()
        self._load_home_feed()

    def _run_home_provider_search(self):
        q = self.home_search_entry.get_text().strip()
        if not q:
            return
        if self.active_provider:
            self.search_provider = self.active_provider
            self._rebuild_provider_chips()
        self.search_entry.set_text(q)
        self.show_page("search")
        self._run_search()

    def _open_home_provider_popover(self):
        if not self.providers:
            return
        pop = Gtk.Popover.new(self.home_prov_btn)
        pop.get_style_context().add_class("cs-popover")
        sc = Gtk.ScrolledWindow()
        sc.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        sc.set_min_content_width(240)
        sc.set_max_content_height(340)
        sc.set_propagate_natural_height(True)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(6)
        box.set_margin_end(6)
        for p in self.providers:
            lang = f" [{p.get('lang', '')}]" if p.get("lang") else ""
            b = Gtk.Button(label=f"{p['name']}{lang}")
            b.set_relief(Gtk.ReliefStyle.NONE)
            b.get_children()[0].set_xalign(0)
            b.get_style_context().add_class("cs-pop-item")
            if p["name"] == self.active_provider:
                b.get_style_context().add_class("cs-pop-item-active")

            def pick(_btn, pname=p["name"]):
                pop.popdown()
                self.active_provider = pname
                self.db.set_setting("active_provider", pname)
                self._update_home_provider_label()
                self._load_home_feed()

            b.connect("clicked", pick)
            box.pack_start(b, False, False, 0)
        sc.add(box)
        pop.add(sc)
        pop.show_all()
        pop.popup()

    def _select_search_provider(self, name: str):
        self.search_provider = name
        self._rebuild_provider_chips()
        if hasattr(self, "search_entry") and self.search_entry.get_text().strip():
            self._run_search()

    def _rebuild_provider_chips(self):
        for ch in self.search_chips_box.get_children():
            self.search_chips_box.remove(ch)
        cur_search = self.search_provider or "All Providers"
        all_b = Gtk.Button(label="All Providers")
        all_b.get_style_context().add_class("cs-btn-primary" if cur_search == "All Providers" else "cs-btn-secondary")
        all_b.connect("clicked", lambda *_: self._select_search_provider("All Providers"))
        self.search_chips_box.pack_start(all_b, False, False, 0)
        for p in self.providers:
            b = Gtk.Button(label=p["name"])
            b.get_style_context().add_class("cs-btn-primary" if cur_search == p["name"] else "cs-btn-secondary")
            b.connect("clicked", lambda *_, nm=p["name"]: self._select_search_provider(nm))
            self.search_chips_box.pack_start(b, False, False, 0)
        self.search_chips_box.show_all()

    # ---------------- HOME PAGE ----------------
    def _build_home_page(self):
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        topbar = Gtk.Box(spacing=8)
        topbar.get_style_context().add_class("cs-topbar")

        # Left: Specific-provider search bar
        self.home_search_entry = Gtk.Entry()
        self.home_search_entry.set_placeholder_text("Search provider...")
        self.home_search_entry.set_width_chars(26)
        self.home_search_entry.get_style_context().add_class("cs-entry")
        self.home_search_entry.connect("activate", lambda *_: self._run_home_provider_search())

        home_search_btn = Gtk.Button()
        home_search_btn.get_style_context().add_class("cs-toolbar-btn")
        hs_box = Gtk.Box(spacing=5)
        hs_box.pack_start(Gtk.Image.new_from_icon_name("system-search-symbolic", Gtk.IconSize.MENU), False, False, 0)
        hs_box.pack_start(Gtk.Label(label="Search"), False, False, 0)
        home_search_btn.add(hs_box)
        home_search_btn.connect("clicked", lambda *_: self._run_home_provider_search())

        topbar.pack_start(self.home_search_entry, False, False, 0)
        topbar.pack_start(home_search_btn, False, False, 0)

        # Right: Upgraded Provider Selector Pill + Refresh
        ref_btn = Gtk.Button()
        ref_btn.get_style_context().add_class("cs-toolbar-btn")
        ref_inner = Gtk.Box(spacing=5)
        ref_inner.pack_start(Gtk.Image.new_from_icon_name("view-refresh-symbolic", Gtk.IconSize.MENU), False, False, 0)
        ref_inner.pack_start(Gtk.Label(label="Refresh"), False, False, 0)
        ref_btn.add(ref_inner)
        ref_btn.connect("clicked", lambda *_: self._load_home_feed(force=True))

        self.home_prov_btn = Gtk.Button()
        self.home_prov_btn.get_style_context().add_class("cs-provider-pill")
        prov_inner = Gtk.Box(spacing=7)
        prov_inner.pack_start(Gtk.Image.new_from_icon_name("view-grid-symbolic", Gtk.IconSize.MENU), False, False, 0)
        self.home_prov_lbl = Gtk.Label(label="No Provider")
        self.home_prov_lang = Gtk.Label()
        self.home_prov_lang.get_style_context().add_class("cs-prov-lang-badge")
        self.home_prov_lang.set_no_show_all(True)
        prov_inner.pack_start(self.home_prov_lbl, False, False, 0)
        prov_inner.pack_start(self.home_prov_lang, False, False, 0)
        prov_inner.pack_start(Gtk.Image.new_from_icon_name("pan-down-symbolic", Gtk.IconSize.MENU), False, False, 0)
        self.home_prov_btn.add(prov_inner)
        self.home_prov_btn.connect("clicked", lambda *_: self._open_home_provider_popover())

        self.home_rand_btn = Gtk.Button()
        self.home_rand_btn.get_style_context().add_class("cs-toolbar-btn")
        rnd_inner = Gtk.Box(spacing=5)
        rnd_inner.pack_start(Gtk.Image.new_from_icon_name("media-playlist-shuffle-symbolic", Gtk.IconSize.MENU), False, False, 0)
        rnd_inner.pack_start(Gtk.Label(label="Random"), False, False, 0)
        self.home_rand_btn.add(rnd_inner)
        self.home_rand_btn.set_no_show_all(True)
        self.home_rand_btn.connect("clicked", lambda *_: self._open_random_home_item())

        topbar.pack_end(ref_btn, False, False, 0)
        topbar.pack_end(self.home_rand_btn, False, False, 0)
        topbar.pack_end(self.home_prov_btn, False, False, 0)
        self._sync_random_btn_visibility()
        outer.pack_start(topbar, False, False, 0)

        # Lightweight section category tabs (Hollywood, South Indian, New Release, etc.)
        self.home_cats_scroll = Gtk.ScrolledWindow()
        self.home_cats_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        self.home_cats_scroll.set_margin_top(8)
        self.home_cats_scroll.set_margin_start(16)
        self.home_cats_scroll.set_margin_end(16)
        self.home_cats_scroll.set_no_show_all(True)
        self.home_cats_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.home_cats_scroll.add(self.home_cats_box)
        outer.pack_start(self.home_cats_scroll, False, False, 0)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.home_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.home_box.set_margin_top(14)
        self.home_box.set_margin_bottom(20)
        self.home_box.set_margin_start(16)
        self.home_box.set_margin_end(16)
        scroll.add(self.home_box)
        outer.pack_start(scroll, True, True, 0)
        self._home_rendered_items = []
        return outer

    def _sync_random_btn_visibility(self):
        if hasattr(self, "home_rand_btn"):
            show_r = self.db.get_setting("show_random_btn", "0") == "1"
            self.home_rand_btn.set_visible(show_r)

    def _open_random_home_item(self):
        pool = list(getattr(self, "_home_rendered_items", []) or [])
        if not pool:
            self.set_status("No items loaded on Home yet.")
            return
        pick = random.choice(pool)
        self.open_details(pick["apiName"], pick["url"], pick)

        self._render_empty_home()
        return outer

    def _render_empty_home(self):
        for ch in self.home_box.get_children():
            self.home_box.remove(ch)
        self._refresh_continue_watching_home()
        if not self.providers:
            panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            panel.get_style_context().add_class("cs-panel")
            t = Gtk.Label(label="Welcome to CloudStream Linux")
            t.get_style_context().add_class("cs-section-title")
            t.set_xalign(0)
            d = Gtk.Label(
                label="Like upstream CloudStream, no video sources are bundled by default.\n"
                "Go to Extensions to add a Cloudstream repository URL (or install a .cs3 plugin)."
            )
            d.set_xalign(0)
            d.set_line_wrap(True)
            btn = Gtk.Button(label="Open Extensions")
            btn.get_style_context().add_class("cs-btn-primary")
            btn.set_halign(Gtk.Align.START)
            btn.connect("clicked", lambda *_: self.show_page("extensions"))
            panel.pack_start(t, False, False, 0)
            panel.pack_start(d, False, False, 0)
            panel.pack_start(btn, False, False, 0)
            self.home_box.pack_start(panel, False, False, 0)
        self.home_box.show_all()

    def _refresh_continue_watching_home(self):
        # Update or insert Continue Watching row if present
        existing = getattr(self, "_cw_box", None)
        if existing and existing.get_parent() == self.home_box:
            self.home_box.remove(existing)
        items = self.db.list_continue_watching(limit=15)
        if not items:
            return
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        title = Gtk.Label(label="Continue Watching")
        title.set_xalign(0)
        title.get_style_context().add_class("cs-section-title")
        box.pack_start(title, False, False, 0)
        row_scroll = Gtk.ScrolledWindow()
        row_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        row_scroll.set_min_content_height(316)
        hb = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        for it in items:
            pos = fmt_time(it["position_sec"])
            card_data = {
                "name": it["title"],
                "url": it["url"],
                "unique_url": it["unique_url"],
                "apiName": it["api_name"],
                "posterUrl": it["poster_url"],
                "type": it["episode_name"] or f"Resume {pos}",
            }
            hb.pack_start(self._make_media_card(card_data, continue_watching=True), False, False, 0)
        row_scroll.add(hb)
        box.pack_start(row_scroll, False, False, 0)
        self._cw_box = box
        self.home_box.pack_start(box, False, False, 0)
        self.home_box.reorder_child(box, 0)
        box.show_all()

    def _on_home_provider_changed(self, combo):
        idx = combo.get_active()
        if 0 <= idx < len(self.providers):
            self.active_provider = self.providers[idx]["name"]
            self.db.set_setting("active_provider", self.active_provider)
            self._rebuild_provider_chips()
            self._load_home_feed()

    def _load_home_feed(self, force: bool = False):
        if not self.active_provider:
            self._render_empty_home()
            return
        prov = next((p for p in self.providers if p["name"] == self.active_provider), None)
        if not prov:
            return
        pname = prov["name"]
        all_pages = prov.get("mainPage") or [{"name": "", "data": "", "horizontalImages": False}]
        if force:
            for k in list(self._home_section_cache.keys()):
                if k[0] == pname:
                    self._home_section_cache.pop(k, None)

        if len(all_pages) <= 1:
            target_indices = [0]
            remaining = 0
        elif self._home_cat_idx >= 0 and self._home_cat_idx < len(all_pages):
            target_indices = [self._home_cat_idx]
            remaining = 0
        else:
            limit = min(len(all_pages), max(6, self._home_loaded_pages))
            target_indices = list(range(limit))
            remaining = max(0, len(all_pages) - len(target_indices))

        def build_sections():
            if len(all_pages) <= 1 and self._home_cat_idx >= 0:
                secs = self._home_section_cache.get((pname, 0), [])
                if 0 <= self._home_cat_idx < len(secs):
                    return [secs[self._home_cat_idx]]
            out = []
            for i in target_indices:
                out.extend(self._home_section_cache.get((pname, i), []))
            return out

        if all((pname, i) in self._home_section_cache for i in target_indices):
            self._rebuild_home_cats()
            self._render_home_sections(build_sections(), remaining)
            self.set_status(f"{pname} loaded")
            return

        self.set_status(f"Loading home: {pname}...")

        def worker():
            try:
                to_fetch = [i for i in target_indices if (pname, i) not in self._home_section_cache]

                def fetch_page(page_idx):
                    mp = all_pages[page_idx]
                    res = self.bridge.call(
                        "get_main_page",
                        {
                            "provider": pname,
                            "page": 1,
                            "name": mp.get("name", ""),
                            "data": mp.get("data", ""),
                            "horizontal": mp.get("horizontalImages", False),
                        },
                        timeout=30,
                    )
                    return page_idx, (res.get("items") or [])

                if to_fetch:
                    with ThreadPoolExecutor(max_workers=min(4, len(to_fetch))) as pool:
                        for page_idx, items in pool.map(fetch_page, to_fetch):
                            self._home_section_cache[(pname, page_idx)] = items

                sections = build_sections()

                def finish_ui():
                    if self.active_provider != pname:
                        return False
                    if len(all_pages) <= 1:
                        self._rebuild_home_cats()
                    self._render_home_sections(sections, remaining)
                    return False

                GLib.idle_add(finish_ui)
                self.set_status(f"{pname} loaded")
            except Exception as exc:
                self.set_status(f"Home error: {exc}")

        threading.Thread(target=worker, daemon=True).start()

    def _load_more_home_sections(self):
        self._home_loaded_pages += 4
        self._load_home_feed()

    def _render_home_sections(self, sections, remaining: int = 0):
        self._home_rendered_items = []
        for ch in self.home_box.get_children():
            self.home_box.remove(ch)
        if self._home_cat_idx < 0:
            self._refresh_continue_watching_home()
        if not sections:
            lbl = Gtk.Label(label="No home items returned by this provider. Try Search.")
            lbl.get_style_context().add_class("cs-muted")
            self.home_box.pack_start(lbl, False, False, 12)

        dedup_across = (self._home_cat_idx < 0 and len(sections) > 1)
        global_seen = set()
        rendered_any = False

        for sec in sections:
            raw_items = sec.get("list") or []
            if not raw_items:
                continue
            local_seen = set()
            items = []
            for it in raw_items:
                k = (it.get("url") or "").strip() or (it.get("name") or "").strip().lower()
                if not k or k in local_seen:
                    continue
                local_seen.add(k)
                if dedup_across and k in global_seen:
                    continue
                items.append(it)
            if not items:
                continue
            if dedup_across:
                for it in items[:24]:
                    k = (it.get("url") or "").strip() or (it.get("name") or "").strip().lower()
                    if k:
                        global_seen.add(k)
            rendered_any = True
            self._home_rendered_items.extend(items[:24])

            title = Gtk.Label(label=sec.get("name") or "Featured")
            title.set_xalign(0)
            title.get_style_context().add_class("cs-section-title")
            self.home_box.pack_start(title, False, False, 0)

            sc = Gtk.ScrolledWindow()
            sc.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
            sc.set_min_content_height(316)
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            for item in items[:24]:
                row.pack_start(self._make_media_card(item), False, False, 0)
            sc.add(row)
            self.home_box.pack_start(sc, False, False, 0)
        if sections and not rendered_any:
            # Fallback if every item was filtered
            for sec in sections[:1]:
                items = sec.get("list") or []
                if items:
                    title = Gtk.Label(label=sec.get("name") or "Featured")
                    title.set_xalign(0)
                    title.get_style_context().add_class("cs-section-title")
                    self.home_box.pack_start(title, False, False, 0)
                    sc = Gtk.ScrolledWindow()
                    sc.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
                    sc.set_min_content_height(316)
                    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
                    for item in items[:24]:
                        row.pack_start(self._make_media_card(item), False, False, 0)
                    sc.add(row)
                    self.home_box.pack_start(sc, False, False, 0)
        if remaining > 0:
            more_btn = Gtk.Button(label=f"Load More Categories ({remaining} remaining)")
            more_btn.set_halign(Gtk.Align.CENTER)
            more_btn.get_style_context().add_class("cs-toolbar-btn")
            more_btn.connect("clicked", lambda *_: self._load_more_home_sections())
            self.home_box.pack_start(more_btn, False, False, 8)
        self.home_box.show_all()

    def _make_media_card(self, item: dict, continue_watching: bool = False):
        try:
            sz_off = int(float(self.db.get_setting("poster_size", "0")))
        except Exception:
            sz_off = 0
        sz_off = max(-2, min(2, sz_off))
        pw = 152 + sz_off * 18
        ph = 216 + sz_off * 24
        cw = pw + 20
        show_title = self.db.get_setting("show_poster_title", "1") == "1"
        show_badge = self.db.get_setting("show_poster_badge", "1") == "1"
        ch = ph + (74 if show_title else 18)

        btn = Gtk.Button()
        btn.set_relief(Gtk.ReliefStyle.NONE)
        btn.set_size_request(cw, ch)
        btn.get_style_context().add_class("cs-card")

        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        poster_ov = Gtk.Overlay()
        poster_ov.set_size_request(pw, ph)
        poster_ov.get_style_context().add_class("cs-poster-frame")

        img = Gtk.Image.new_from_icon_name("video-x-generic-symbolic", Gtk.IconSize.DND)
        img.set_size_request(pw, ph)
        self.posters.load_into(img, item.get("posterUrl"), pw, ph, item.get("posterHeaders"), cover=True, radius=9)
        poster_ov.add(img)

        badge_text = ""
        if show_badge:
            if item.get("quality"):
                badge_text = str(item["quality"])
            elif item.get("score"):
                try:
                    badge_text = f"★ {float(item['score']):.1f}"
                except Exception:
                    pass
        if badge_text:
            badge = Gtk.Label(label=badge_text)
            badge.get_style_context().add_class("cs-card-badge")
            badge.set_halign(Gtk.Align.END)
            badge.set_valign(Gtk.Align.START)
            poster_ov.add_overlay(badge)

        vbox.pack_start(poster_ov, False, False, 0)

        if show_title:
            title = Gtk.Label(label=item.get("name") or "Untitled")
            title.set_xalign(0)
            title.set_ellipsize(Pango.EllipsizeMode.END)
            title.set_max_width_chars(max(12, int(pw / 8.5)))
            title.get_style_context().add_class("cs-card-title")
            vbox.pack_start(title, False, False, 0)

            raw_type = MEDIA_TYPE_DISPLAY.get(item.get("type"), item.get("type"))
            meta_parts = [p for p in (raw_type, str(item["year"]) if item.get("year") else None) if p]
            sub = Gtk.Label(label=" • ".join(meta_parts) if meta_parts else (item.get("apiName") or ""))
            sub.set_xalign(0)
            sub.set_ellipsize(Pango.EllipsizeMode.END)
            sub.set_max_width_chars(max(14, int(pw / 7.5)))
            sub.get_style_context().add_class("cs-card-sub")
            vbox.pack_start(sub, False, False, 0)

        btn.add(vbox)
        btn.connect("clicked", lambda *_, it=item: self.open_details(it["apiName"], it["url"], it))
        if continue_watching:
            btn.connect("button-press-event", lambda w, ev, it=item: self._on_cw_card_press(ev, it))
        elif item.get("_library_row"):
            btn.connect("button-press-event", lambda w, ev, it=item: self._on_lib_card_press(ev, it))
        return btn

    def _make_icon_menu_item(self, icon_name: str, text: str, danger: bool = False) -> Gtk.MenuItem:
        item = Gtk.MenuItem()
        row = Gtk.Box(spacing=8)
        img = Gtk.Image.new_from_icon_name(icon_name, Gtk.IconSize.MENU)
        lbl = Gtk.Label(label=text)
        lbl.set_xalign(0)
        row.pack_start(img, False, False, 0)
        row.pack_start(lbl, True, True, 0)
        item.add(row)
        if danger:
            item.get_style_context().add_class("cs-menu-danger")
        return item

    def _popup_context_menu(self, menu: Gtk.Menu, event):
        menu.get_style_context().add_class("cs-menu")
        self._ctx_menu = menu

        def on_deact(*_):
            if getattr(self, "_ctx_menu", None) is menu:
                self._ctx_menu = None

        menu.connect("deactivate", on_deact)
        menu.show_all()
        menu.popup_at_pointer(event)

    def _on_lib_card_press(self, event, item: dict):
        if event.button != 3:
            return False
        row = item.get("_library_row") or {}
        u = row.get("unique_url") or item.get("url")
        cur_wt = row.get("watch_type", 5)
        menu = Gtk.Menu()
        info_item = self._make_icon_menu_item("dialog-information-symbolic", "More Info")
        info_item.connect("activate", lambda *_, it=item: self.open_details(it["apiName"], it["url"], it))
        menu.append(info_item)
        menu.append(Gtk.SeparatorMenuItem())
        for wt_id, wt_label in WATCH_TYPE_LABELS[:-1]:
            if wt_id == cur_wt:
                continue
            mv = self._make_icon_menu_item("folder-symbolic", f"Move to {wt_label}")
            mv.connect(
                "activate",
                lambda *_, wid=wt_id, rw=row: (
                    self.db.set_library_watch_type(
                        rw["unique_url"], rw["title"], rw["api_name"], rw["url"], rw.get("poster_url") or "", rw.get("media_type") or "", wid
                    ),
                    self._refresh_library(),
                ),
            )
            menu.append(mv)
        menu.append(Gtk.SeparatorMenuItem())
        rem_item = self._make_icon_menu_item("user-trash-symbolic", "Remove from Library", danger=True)
        rem_item.connect(
            "activate",
            lambda *_, u_url=u, rw=row: (
                self.db.set_library_watch_type(
                    u_url, rw.get("title", ""), rw.get("api_name", ""), rw.get("url", ""), rw.get("poster_url", ""), rw.get("media_type", ""), 5
                ),
                self._refresh_library(),
            ),
        )
        menu.append(rem_item)
        self._popup_context_menu(menu, event)
        return True

    def _on_cw_card_press(self, event, item: dict):
        if event.button != 3:
            return False
        menu = Gtk.Menu()
        info_item = self._make_icon_menu_item("dialog-information-symbolic", "More Info")
        info_item.connect("activate", lambda *_, it=item: self.open_details(it["apiName"], it["url"], it))
        menu.append(info_item)
        menu.append(Gtk.SeparatorMenuItem())
        rem_item = self._make_icon_menu_item("user-trash-symbolic", "Remove from Continue Watching", danger=True)
        rem_item.connect("activate", lambda *_, u=item.get("unique_url") or item.get("url"): self._remove_continue_watching(u))
        menu.append(rem_item)
        self._popup_context_menu(menu, event)
        return True

    def _remove_continue_watching(self, unique_url: str):
        if not unique_url:
            return
        self.db.delete_watch_history(unique_url)
        self._refresh_continue_watching_home()
        if self.page_stack.get_visible_child_name() == "library":
            self._refresh_library()

    # ---------------- SEARCH PAGE ----------------
    def _build_search_page(self):
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        bar = Gtk.Box(spacing=8)
        bar.get_style_context().add_class("cs-topbar")

        self.search_entry = Gtk.Entry()
        self.search_entry.set_placeholder_text("Search movies, series, anime...")
        self.search_entry.get_style_context().add_class("cs-entry")
        self._suggest_timer_id = 0
        self._suggest_gen = 0
        self._suggest_items = []
        self._suggest_sel_idx = -1
        self._suppress_suggest = False
        self.search_entry.connect("changed", self._on_search_entry_changed)
        self.search_entry.connect("key-press-event", self._on_search_entry_key)
        self.search_entry.connect("focus-out-event", lambda *_: GLib.timeout_add(160, self._hide_suggestions_if_unfocused) and False)
        self.search_entry.connect("activate", lambda *_: self._run_search())

        go_btn = Gtk.Button()
        go_btn.get_style_context().add_class("cs-btn-primary")
        go_inner = Gtk.Box(spacing=6)
        go_inner.pack_start(Gtk.Image.new_from_icon_name("system-search-symbolic", Gtk.IconSize.MENU), False, False, 0)
        go_inner.pack_start(Gtk.Label(label="Search"), False, False, 0)
        go_btn.add(go_inner)
        go_btn.connect("clicked", lambda *_: self._run_search())

        bar.pack_start(self.search_entry, True, True, 0)
        bar.pack_start(go_btn, False, False, 0)
        outer.pack_start(bar, False, False, 0)

        # Docked YouTube-style live suggestions box (direct Box child, immune to Overlay/Popover WM quirks)
        self.search_suggest_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.search_suggest_box.get_style_context().add_class("cs-suggest-panel")
        self.search_suggest_box.set_margin_top(6)
        self.search_suggest_box.set_margin_start(16)
        self.search_suggest_box.set_margin_end(16)
        self.search_suggest_box.set_no_show_all(True)
        self.search_suggest_box.hide()
        outer.pack_start(self.search_suggest_box, False, False, 0)

        # Below-bar selectors: Provider chips on left + minimal Type filter pill on right
        filters_row = Gtk.Box(spacing=8)
        filters_row.set_margin_top(8)
        filters_row.set_margin_start(16)
        filters_row.set_margin_end(16)

        s_chips_sc = Gtk.ScrolledWindow()
        s_chips_sc.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        self.search_chips_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        s_chips_sc.add(self.search_chips_box)
        filters_row.pack_start(s_chips_sc, True, True, 0)

        self.search_type = "All Types"
        self.search_type_btn = Gtk.Button()
        self.search_type_btn.get_style_context().add_class("cs-lib-pill")
        st_inner = Gtk.Box(spacing=5)
        self.search_type_lbl = Gtk.Label(label="All Types")
        st_inner.pack_start(self.search_type_lbl, False, False, 0)
        st_inner.pack_start(Gtk.Image.new_from_icon_name("pan-down-symbolic", Gtk.IconSize.MENU), False, False, 0)
        self.search_type_btn.add(st_inner)
        self.search_type_btn.connect("clicked", lambda *_: self._open_search_type_popover())
        filters_row.pack_end(self.search_type_btn, False, False, 0)
        outer.pack_start(filters_row, False, False, 0)

        self.search_history_wrap = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.search_history_wrap.get_style_context().add_class("cs-history-bar")
        self.search_history_wrap.set_margin_top(8)
        self.search_history_wrap.set_margin_start(16)
        self.search_history_wrap.set_margin_end(16)

        hist_hdr = Gtk.Box(spacing=5)
        hist_hdr.pack_start(Gtk.Image.new_from_icon_name("document-open-recent-symbolic", Gtk.IconSize.MENU), False, False, 0)
        hist_lbl = Gtk.Label(label="Recent")
        hist_lbl.get_style_context().add_class("cs-history-title")
        hist_hdr.pack_start(hist_lbl, False, False, 0)
        self.search_history_wrap.pack_start(hist_hdr, False, False, 0)

        h_sc = Gtk.ScrolledWindow()
        h_sc.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        self.search_history_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        h_sc.add(self.search_history_box)
        self.search_history_wrap.pack_start(h_sc, True, True, 0)

        clr_hist_btn = Gtk.Button(label="Clear all")
        clr_hist_btn.set_relief(Gtk.ReliefStyle.NONE)
        clr_hist_btn.get_style_context().add_class("cs-history-clear")
        clr_hist_btn.connect("clicked", lambda *_: (self.db.clear_search_history(), self._refresh_search_history()))
        self.search_history_wrap.pack_end(clr_hist_btn, False, False, 0)
        outer.pack_start(self.search_history_wrap, False, False, 0)

        sc = Gtk.ScrolledWindow()
        sc.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.search_results_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.search_results_box.set_margin_top(12)
        self.search_results_box.set_margin_start(16)
        self.search_results_box.set_margin_end(16)
        self.search_results_box.set_margin_bottom(20)
        sc.add(self.search_results_box)
        outer.pack_start(sc, True, True, 0)
        self._refresh_search_history()
        return outer

    def _refresh_search_history(self):
        if not hasattr(self, "search_history_box"):
            return
        for ch in self.search_history_box.get_children():
            self.search_history_box.remove(ch)
        rows = self.db.list_search_history(limit=20)
        if not rows or self.db.get_setting("search_suggestions_enabled", "1") != "1":
            self.search_history_wrap.set_no_show_all(True)
            self.search_history_wrap.hide()
            return
        self.search_history_wrap.set_no_show_all(False)
        for row in rows:
            q = row["query"]
            pill = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=3)
            pill.get_style_context().add_class("cs-history-pill")
            q_btn = Gtk.Button()
            q_btn.set_relief(Gtk.ReliefStyle.NONE)
            q_btn.get_style_context().add_class("cs-history-btn")
            qb_box = Gtk.Box(spacing=5)
            qb_box.pack_start(Gtk.Image.new_from_icon_name("system-search-symbolic", Gtk.IconSize.MENU), False, False, 0)
            qb_box.pack_start(Gtk.Label(label=q), False, False, 0)
            q_btn.add(qb_box)
            q_btn.connect("clicked", lambda *_, txt=q: (self.search_entry.set_text(txt), self._run_search()))
            x_btn = Gtk.Button(label="×")
            x_btn.set_relief(Gtk.ReliefStyle.NONE)
            x_btn.get_style_context().add_class("cs-history-del")
            x_btn.connect("clicked", lambda *_, txt=q: (self.db.delete_search_history(txt), self._refresh_search_history()))
            pill.pack_start(q_btn, False, False, 0)
            pill.pack_start(x_btn, False, False, 0)
            self.search_history_box.pack_start(pill, False, False, 0)
        self.search_history_wrap.show_all()

    def _hide_search_suggestions(self):
        if getattr(self, "_suggest_timer_id", 0):
            GLib.source_remove(self._suggest_timer_id)
            self._suggest_timer_id = 0
        self._suggest_sel_idx = -1
        if hasattr(self, "search_suggest_box"):
            self.search_suggest_box.hide()

    def _hide_suggestions_if_unfocused(self):
        if hasattr(self, "search_entry") and not self.search_entry.has_focus():
            if hasattr(self, "search_suggest_box"):
                self.search_suggest_box.hide()
        return False

    def _set_search_text_quiet(self, text: str):
        self._suppress_suggest = True
        try:
            self.search_entry.set_text(text)
        finally:
            self._suppress_suggest = False

    def _local_search_suggestions(self, q_low: str, limit: int = 4) -> list:
        out = []
        seen = set()
        words = [w for w in q_low.split() if w]
        def matches(tl: str) -> bool:
            return q_low in tl or (len(words) > 1 and all(w in tl for w in words))

        for row in (self.db.list_search_history(limit=25) or []):
            t = (row.get("query") or "").strip()
            tl = t.lower()
            if t and matches(tl) and tl not in seen:
                seen.add(tl)
                out.append({"title": t, "meta": "Recent", "source": "history"})
                if len(out) >= limit:
                    return out
        for src in (self.db.list_library() or []) + (self.db.list_continue_watching(limit=30) or []):
            t = (src.get("title") or "").strip()
            tl = t.lower()
            if t and matches(tl) and tl not in seen:
                seen.add(tl)
                out.append({"title": t, "meta": "Saved", "source": "history"})
                if len(out) >= limit:
                    return out
        for secs in (getattr(self, "_home_section_cache", {}) or {}).values():
            for sec in (secs or []):
                for item in (sec.get("list") or []):
                    t = (item.get("name") or item.get("title") or "").strip()
                    tl = t.lower()
                    if t and matches(tl) and tl not in seen:
                        seen.add(tl)
                        out.append({"title": t, "meta": "Catalog", "source": "suggest"})
                        if len(out) >= limit:
                            return out
        return out

    def _render_search_suggestions(self, items: list):
        if not hasattr(self, "search_suggest_box"):
            return
        for ch in self.search_suggest_box.get_children():
            self.search_suggest_box.remove(ch)
        self._suggest_items = list(items or [])[:8]
        self._suggest_sel_idx = -1
        if not self._suggest_items:
            self.search_suggest_box.hide()
            return
        for _idx, it in enumerate(self._suggest_items):
            btn = Gtk.Button()
            btn.set_relief(Gtk.ReliefStyle.NONE)
            btn.set_can_focus(False)
            btn.get_style_context().add_class("cs-suggest-row")
            row = Gtk.Box(spacing=8)
            icon_nm = "document-open-recent-symbolic" if it.get("source") == "history" else "system-search-symbolic"
            row.pack_start(Gtk.Image.new_from_icon_name(icon_nm, Gtk.IconSize.MENU), False, False, 0)
            tlbl = Gtk.Label(label=it["title"])
            tlbl.set_xalign(0)
            tlbl.set_ellipsize(Pango.EllipsizeMode.END)
            row.pack_start(tlbl, True, True, 0)
            if it.get("meta"):
                mlbl = Gtk.Label(label=it["meta"])
                mlbl.get_style_context().add_class("cs-suggest-meta")
                row.pack_end(mlbl, False, False, 0)
            btn.add(row)
            btn.connect("clicked", lambda *_, title=it["title"]: self._pick_suggestion(title))
            btn.show_all()
            self.search_suggest_box.pack_start(btn, False, False, 0)
        self.search_suggest_box.show()

    def _pick_suggestion(self, title: str):
        self._set_search_text_quiet(title)
        self.search_entry.set_position(-1)
        self._hide_search_suggestions()
        self._run_search()

    def _on_search_entry_changed(self, _entry):
        if getattr(self, "_suppress_suggest", False):
            return
        if getattr(self, "_suggest_timer_id", 0):
            GLib.source_remove(self._suggest_timer_id)
            self._suggest_timer_id = 0
        if self.db.get_setting("search_suggestions_enabled", "1") != "1":
            self._hide_search_suggestions()
            return
        q = self.search_entry.get_text().strip()
        if not q:
            self._suggest_gen += 1
            self._hide_search_suggestions()
            self._search_gen = getattr(self, "_search_gen", 0) + 1
            for ch in self.search_results_box.get_children():
                self.search_results_box.remove(ch)
            cur_st = (self.status_lbl.get_text() or "") if hasattr(self, "status_lbl") else ""
            if cur_st.startswith(("Found ", "Searching ", "No results ")):
                self._reset_idle_status()
            return
        if len(q) < 2:
            self._suggest_gen += 1
            self._hide_search_suggestions()
            return
        q_low = q.lower()
        local = self._local_search_suggestions(q_low, limit=4)
        self._render_search_suggestions(local)
        self._suggest_gen += 1
        gen = self._suggest_gen

        def fire():
            self._suggest_timer_id = 0
            def worker():
                remote = fetch_search_suggestions(q, limit=8)
                # If direct DNS blocked web autocomplete, fall back to active provider via bridge (Google DoH)
                if not remote and self.providers:
                    pname = self.active_provider or self.providers[0]["name"]
                    try:
                        res = self.bridge.call("search", {"provider": pname, "query": q, "page": 1}, timeout=4)
                        for it in (res.get("items") or [])[:6]:
                            nm = (it.get("name") or "").strip()
                            if nm:
                                yr = str(it.get("year") or "")
                                remote.append({"title": nm, "meta": yr or pname, "source": "suggest"})
                    except Exception:
                        pass
                if gen != self._suggest_gen:
                    return
                merged = list(local)
                seen = {x["title"].lower() for x in merged}
                for it in remote:
                    tl = it["title"].lower()
                    if tl not in seen and len(merged) < 8:
                        seen.add(tl)
                        merged.append(it)
                def deliver():
                    if gen == self._suggest_gen and self.search_entry.get_text().strip().lower() == q_low:
                        self._render_search_suggestions(merged)
                    return False
                GLib.idle_add(deliver)
            threading.Thread(target=worker, daemon=True).start()
            return False

        self._suggest_timer_id = GLib.timeout_add(180, fire)

    def _on_search_entry_key(self, _widget, event):
        kv = event.keyval
        if not self._suggest_items or not self.search_suggest_box.get_visible():
            return False
        if kv == Gdk.KEY_Escape:
            self._hide_search_suggestions()
            return True
        if kv in (Gdk.KEY_Down, Gdk.KEY_Up):
            step = 1 if kv == Gdk.KEY_Down else -1
            n = len(self._suggest_items)
            self._suggest_sel_idx = (self._suggest_sel_idx + step) % n
            children = self.search_suggest_box.get_children()
            for i, ch in enumerate(children):
                ctx = ch.get_style_context()
                if i == self._suggest_sel_idx:
                    ctx.add_class("cs-pop-item-active")
                else:
                    ctx.remove_class("cs-pop-item-active")
            return True
        if kv in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and 0 <= self._suggest_sel_idx < len(self._suggest_items):
            self._pick_suggestion(self._suggest_items[self._suggest_sel_idx]["title"])
            return True
        return False

    def _open_search_type_popover(self):
        pop = Gtk.Popover.new(self.search_type_btn)
        pop.get_style_context().add_class("cs-popover")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(6)
        box.set_margin_end(6)
        for t_id, t_lbl in (
            ("All Types", "All Types"),
            ("Movie", "Movies"),
            ("TvSeries", "Series"),
            ("Anime", "Anime"),
            ("AnimeMovie", "Anime Movies"),
            ("Cartoon", "Cartoons"),
            ("AsianDrama", "Asian Drama"),
            ("Documentary", "Documentaries"),
        ):
            b = Gtk.Button(label=t_lbl)
            b.set_relief(Gtk.ReliefStyle.NONE)
            b.get_children()[0].set_xalign(0)
            b.get_style_context().add_class("cs-pop-item")
            if t_id == self.search_type:
                b.get_style_context().add_class("cs-pop-item-active")

            def pick(_btn, tid=t_id, tlbl=t_lbl):
                pop.popdown()
                self.search_type = tid
                self.search_type_lbl.set_text(tlbl)
                if self.search_entry.get_text().strip():
                    self._run_search()

            b.connect("clicked", pick)
            box.pack_start(b, False, False, 0)
        pop.add(box)
        pop.show_all()
        pop.popup()

    def _run_search(self):
        self._hide_search_suggestions()
        query = self.search_entry.get_text().strip()
        if not query:
            return
        self.db.add_search_history(query)
        self._refresh_search_history()
        if not self.providers:
            self.set_status("Install a plugin in Extensions first.")
            return

        sel_prov = self.search_provider or "All Providers"
        sel_type = getattr(self, "search_type", "All Types")
        is_single = sel_prov != "All Providers"
        adv_search = self.db.get_setting("advanced_search", "1") == "1"
        targets = [p for p in self.providers if p["name"] == sel_prov] if is_single else list(self.providers)

        for ch in self.search_results_box.get_children():
            self.search_results_box.remove(ch)
        self.set_status(f"Searching '{query}' across {len(targets)} provider(s)...")
        search_gen = getattr(self, "_search_gen", 0) + 1
        self._search_gen = search_gen

        raw_pm = self.db.get_setting("preferred_media_list", "")
        pref_set = None
        if raw_pm:
            try:
                lst = json.loads(raw_pm)
                if isinstance(lst, list) and 0 < len(lst) < 10:
                    pref_set = set(lst)
            except Exception:
                pref_set = None

        def search_one(p):
            res = self.bridge.call("search", {"provider": p["name"], "query": query, "page": 1}, timeout=20)
            items = []
            for it in res.get("items") or []:
                it_type = it.get("type")
                if sel_type and sel_type != "All Types":
                    if it_type != sel_type:
                        continue
                elif pref_set is not None and it_type and it_type not in pref_set:
                    continue
                items.append(it)
            return items

        def add_provider_section(prov_name: str, items: list):
            if getattr(self, "_search_gen", 0) != search_gen:
                return False
            if self.search_results_box.get_children():
                sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
                sep.get_style_context().add_class("cs-divider")
                self.search_results_box.pack_start(sep, False, False, 4)

            hdr = Gtk.Box(spacing=8)
            title = Gtk.Label(label=prov_name)
            title.set_xalign(0)
            title.get_style_context().add_class("cs-section-title")
            cnt_badge = Gtk.Label(label=f"{len(items)} results")
            cnt_badge.set_valign(Gtk.Align.CENTER)
            cnt_badge.get_style_context().add_class("cs-count-pill")
            hdr.pack_start(title, False, False, 0)
            hdr.pack_start(cnt_badge, False, False, 0)
            self.search_results_box.pack_start(hdr, False, False, 0)

            if is_single or not adv_search:
                flow = Gtk.FlowBox()
                flow.set_valign(Gtk.Align.START)
                flow.set_max_children_per_line(10)
                flow.set_selection_mode(Gtk.SelectionMode.NONE)
                flow.set_row_spacing(10)
                flow.set_column_spacing(10)
                for it in items[:80]:
                    flow.add(self._make_media_card(it))
                self.search_results_box.pack_start(flow, False, False, 0)
            else:
                row_sc = Gtk.ScrolledWindow()
                row_sc.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
                row_sc.set_min_content_height(316)
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
                for it in items[:30]:
                    row.pack_start(self._make_media_card(it), False, False, 0)
                row_sc.add(row)
                self.search_results_box.pack_start(row_sc, False, False, 0)

            self.search_results_box.show_all()
            return False

        def worker():
            total = 0
            with ThreadPoolExecutor(max_workers=min(6, max(1, len(targets)))) as pool:
                futs = {pool.submit(search_one, p): p for p in targets}
                for fut in as_completed(futs):
                    if getattr(self, "_search_gen", 0) != search_gen:
                        return
                    p = futs[fut]
                    try:
                        items = fut.result()
                        if items:
                            total += len(items)
                            GLib.idle_add(lambda nm=p["name"], its=items: add_provider_section(nm, its))
                    except Exception as exc:
                        print(f"[search] {p['name']} error: {exc}")
            if getattr(self, "_search_gen", 0) == search_gen:
                if total == 0:
                    def show_empty():
                        if getattr(self, "_search_gen", 0) != search_gen:
                            return False
                        lbl = Gtk.Label(label=f"No results found for '{query}'.")
                        lbl.get_style_context().add_class("cs-muted")
                        self.search_results_box.pack_start(lbl, False, False, 12)
                        self.search_results_box.show_all()
                        return False
                    GLib.idle_add(show_empty)
                self.set_status(f"Found {total} results")

        threading.Thread(target=worker, daemon=True).start()

    # ---------------- DETAILS PAGE ----------------
    def _build_details_page(self):
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        top = Gtk.Box(spacing=8)
        top.get_style_context().add_class("cs-topbar")
        back = Gtk.Button(label="Back")
        back.get_style_context().add_class("cs-btn-secondary")
        back.connect("clicked", lambda *_: self.show_page(self._previous_page))
        self.det_header_lbl = Gtk.Label(label="Details")
        self.det_header_lbl.set_xalign(0)
        top.pack_start(back, False, False, 0)
        top.pack_start(self.det_header_lbl, True, True, 6)
        outer.pack_start(top, False, False, 0)

        sc = Gtk.ScrolledWindow()
        self.det_body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        self.det_body.set_margin_top(16)
        self.det_body.set_margin_bottom(24)
        self.det_body.set_margin_start(20)
        self.det_body.set_margin_end(20)
        sc.add(self.det_body)
        outer.pack_start(sc, True, True, 0)
        return outer

    def open_details(self, api_name: str, url: str, preview: dict = None):
        self.page_stack.set_visible_child_name("details")
        self.det_header_lbl.set_text(f"{preview.get('name', 'Loading...')} ({api_name})" if preview else api_name)
        ckey = (api_name, url)
        cached = self._details_cache.get(ckey)
        if cached is not None:
            self._details_cache.move_to_end(ckey)
            self._render_details(cached)
            self.set_status(f"Loaded {cached.get('name', '')}")
            return

        for ch in self.det_body.get_children():
            self.det_body.remove(ch)
        spinner = Gtk.Spinner()
        spinner.start()
        self.det_body.pack_start(spinner, False, False, 20)
        self.det_body.show_all()
        self.set_status(f"Loading details from {api_name}...")

        def worker():
            try:
                data = self.bridge.call("load", {"provider": api_name, "url": url}, timeout=30)
                self._details_cache[ckey] = data
                while len(self._details_cache) > 24:
                    self._details_cache.popitem(last=False)
                GLib.idle_add(lambda: self._render_details(data))
                self.set_status(f"Loaded {data.get('name', '')}")
                if enrich_media_metadata(data):
                    GLib.idle_add(lambda: self._render_details(data) if self._current_details is data else False)
            except Exception as exc:
                GLib.idle_add(lambda: self._render_details_error(str(exc)))
                self.set_status(f"Load failed: {exc}")

        threading.Thread(target=worker, daemon=True).start()

    def _render_details_error(self, err: str):
        for ch in self.det_body.get_children():
            self.det_body.remove(ch)
        lbl = Gtk.Label(label=f"Failed to load item:\n{err}")
        lbl.set_line_wrap(True)
        self.det_body.pack_start(lbl, False, False, 12)
        self.det_body.show_all()

    def _make_library_selector(self, unique_url: str, data: dict) -> Gtk.Button:
        cur_wt = self.db.get_library_watch_type(unique_url)
        btn = Gtk.Button()
        btn.get_style_context().add_class("cs-lib-pill")
        inner = Gtk.Box(spacing=6)
        icon = Gtk.Image.new_from_icon_name("user-bookmarks-symbolic", Gtk.IconSize.MENU)
        lbl = Gtk.Label()
        arrow = Gtk.Image.new_from_icon_name("pan-down-symbolic", Gtk.IconSize.MENU)
        inner.pack_start(icon, False, False, 0)
        inner.pack_start(lbl, False, False, 0)
        inner.pack_start(arrow, False, False, 0)
        btn.add(inner)

        def sync_btn(wt_val: int):
            ctx = btn.get_style_context()
            if 0 <= wt_val <= 4:
                label = dict(WATCH_TYPE_LABELS).get(wt_val, "In Library")
                lbl.set_text(label)
                ctx.add_class("cs-lib-pill-active")
            else:
                lbl.set_text("Library")
                ctx.remove_class("cs-lib-pill-active")

        sync_btn(cur_wt)

        def open_pop(*_):
            active_wt = self.db.get_library_watch_type(unique_url)
            pop = Gtk.Popover.new(btn)
            pop.get_style_context().add_class("cs-popover")
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
            box.set_margin_top(6)
            box.set_margin_bottom(6)
            box.set_margin_start(6)
            box.set_margin_end(6)
            for wt_id, wt_label in WATCH_TYPE_LABELS:
                text = "Remove from Library" if wt_id == 5 else wt_label
                b = Gtk.Button(label=text)
                b.set_relief(Gtk.ReliefStyle.NONE)
                b.get_children()[0].set_xalign(0)
                b.get_style_context().add_class("cs-pop-item")
                if wt_id == active_wt:
                    b.get_style_context().add_class("cs-pop-item-active")

                def pick(_btn, wid=wt_id):
                    pop.popdown()
                    self.db.set_library_watch_type(
                        unique_url=unique_url,
                        title=data.get("name") or "",
                        api_name=data.get("apiName") or "",
                        url=data.get("url") or "",
                        poster_url=data.get("posterUrl") or "",
                        media_type=data.get("type") or "",
                        watch_type=wid,
                    )
                    sync_btn(wid)

                b.connect("clicked", pick)
                box.pack_start(b, False, False, 0)
            pop.add(box)
            pop.show_all()
            pop.popup()

        btn.connect("clicked", open_pop)
        return btn

    def _make_person_card(self, person: dict) -> Gtk.Box:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        card.set_size_request(108, -1)
        card.get_style_context().add_class("cs-person-card")

        img = Gtk.Image.new_from_icon_name("avatar-default-symbolic", Gtk.IconSize.DIALOG)
        img.set_size_request(96, 122)
        if person.get("image"):
            self.posters.load_into(img, person["image"], 96, 122, cover=True)
        card.pack_start(img, False, False, 0)

        nm = Gtk.Label(label=person.get("name") or "Unknown")
        nm.set_xalign(0)
        nm.set_ellipsize(Pango.EllipsizeMode.END)
        nm.set_max_width_chars(14)
        nm.get_style_context().add_class("cs-person-name")
        card.pack_start(nm, False, False, 0)

        role_parts = []
        if person.get("role"):
            role_parts.append(str(person["role"]))
        if person.get("voiceActor"):
            role_parts.append(f"VA: {person['voiceActor']}")
        role_txt = " • ".join(role_parts) or "Cast"
        rl = Gtk.Label(label=role_txt)
        rl.set_xalign(0)
        rl.set_ellipsize(Pango.EllipsizeMode.END)
        rl.set_max_width_chars(14)
        is_crew = any(k in role_txt.lower() for k in ("director", "creator", "writer", "producer"))
        rl.get_style_context().add_class("cs-person-role-crew" if is_crew else "cs-person-role")
        card.pack_start(rl, False, False, 0)
        return card

    def _attach_hero_backdrop(self, hero: Gtk.Widget, url: str, is_fallback: bool, headers: dict = None):
        hero._bg_pb = None

        def draw_bg(widget, cr):
            alloc = widget.get_allocation()
            w, h = max(1, alloc.width), max(1, alloc.height)
            r = 14.0
            cr.save()
            cr.new_sub_path()
            cr.arc(w - r, r, r, -math.pi / 2, 0)
            cr.arc(w - r, h - r, r, 0, math.pi / 2)
            cr.arc(r, h - r, r, math.pi / 2, math.pi)
            cr.arc(r, r, r, math.pi, 3 * math.pi / 2)
            cr.close_path()
            cr.clip()

            cr.set_source_rgb(0.086, 0.090, 0.110)
            cr.paint()

            pb = getattr(widget, "_bg_pb", None)
            if pb is not None:
                sw, sh = pb.get_width(), pb.get_height()
                scale = max(w / max(1, sw), h / max(1, sh))
                dx = (w - sw * scale) * 0.5
                dy = (h - sh * scale) * 0.25
                cr.save()
                cr.translate(dx, dy)
                cr.scale(scale, scale)
                Gdk.cairo_set_source_pixbuf(cr, pb, 0, 0)
                cr.paint_with_alpha(0.42 if is_fallback else 0.78)
                cr.restore()

            # Balanced left-to-right readability scrim + gentle bottom edge fade so banner artwork stays bright
            h_grad = cairo.LinearGradient(0, 0, w, 0)
            h_grad.add_color_stop_rgba(0.0, 0.075, 0.078, 0.098, 0.74)
            h_grad.add_color_stop_rgba(0.42, 0.075, 0.078, 0.098, 0.38)
            h_grad.add_color_stop_rgba(1.0, 0.075, 0.078, 0.098, 0.12)
            cr.set_source(h_grad)
            cr.paint()

            v_grad = cairo.LinearGradient(0, 0, 0, h)
            v_grad.add_color_stop_rgba(0.0, 0.075, 0.078, 0.098, 0.0)
            v_grad.add_color_stop_rgba(0.72, 0.086, 0.090, 0.110, 0.18)
            v_grad.add_color_stop_rgba(1.0, 0.086, 0.090, 0.110, 0.52)
            cr.set_source(v_grad)
            cr.paint()
            cr.restore()
            return False

        hero.connect("draw", draw_bg)
        if url:
            self.posters.load_pixbuf(
                url,
                lambda pb: (setattr(hero, "_bg_pb", pb), hero.queue_draw()),
                width=1280,
                height=720,
                headers=headers,
                cover=False,
            )

    def _render_details(self, data: dict):
        self._current_details = data
        for ch in self.det_body.get_children():
            self.det_body.remove(ch)

        hero = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=20)
        hero.get_style_context().add_class("cs-hero-canvas")

        poster_frame = Gtk.Box()
        poster_frame.get_style_context().add_class("cs-det-poster")
        poster_frame.set_valign(Gtk.Align.START)
        poster = Gtk.Image.new_from_icon_name("video-x-generic-symbolic", Gtk.IconSize.DND)
        poster.set_size_request(185, 268)
        self.posters.load_into(poster, data.get("posterUrl"), 185, 268, data.get("posterHeaders"), cover=True)
        poster_frame.add(poster)
        hero.pack_start(poster_frame, False, False, 0)

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        title = Gtk.Label(label=data.get("name") or "Untitled")
        title.set_xalign(0)
        title.set_line_wrap(True)
        title.get_style_context().add_class("cs-det-title")
        info.pack_start(title, False, False, 0)

        # Structured info pills: type, starting year, IMDb rating, duration, status
        pills_row = Gtk.FlowBox()
        pills_row.set_selection_mode(Gtk.SelectionMode.NONE)
        pills_row.set_row_spacing(6)
        pills_row.set_column_spacing(6)
        pills_row.set_max_children_per_line(12)

        def add_pill(text: str, cls: str = "cs-meta-pill"):
            lbl = Gtk.Label(label=text)
            lbl.get_style_context().add_class(cls)
            pills_row.add(lbl)

        if data.get("type"):
            add_pill(MEDIA_TYPE_DISPLAY.get(data["type"], data["type"]))
        if data.get("year"):
            add_pill(f"Year {data['year']}")
        if data.get("imdbRating"):
            add_pill(f"IMDb ★ {float(data['imdbRating']):.1f}/10", "cs-imdb-pill")
        elif data.get("score"):
            add_pill(f"Rating ★ {float(data['score']):.1f}/10", "cs-imdb-pill")
        if data.get("duration"):
            add_pill(f"{data['duration']} min")
        if data.get("showStatus"):
            add_pill(str(data["showStatus"]))
        if data.get("contentRating"):
            add_pill(str(data["contentRating"]))
        if len(pills_row.get_children()) > 0:
            info.pack_start(pills_row, False, False, 0)

        # Categories / genres chips (Crime, Romance, Drama, Mystery, etc.)
        tags = data.get("tags") or []
        if tags:
            cat_flow = Gtk.FlowBox()
            cat_flow.set_selection_mode(Gtk.SelectionMode.NONE)
            cat_flow.set_row_spacing(5)
            cat_flow.set_column_spacing(5)
            cat_flow.set_max_children_per_line(16)
            for tag in tags[:14]:
                tl = Gtk.Label(label=str(tag))
                tl.get_style_context().add_class("cs-cat-chip")
                cat_flow.add(tl)
            info.pack_start(cat_flow, False, False, 0)

        plot = Gtk.Label(label=data.get("plot") or "No description.")
        plot.set_xalign(0)
        plot.set_line_wrap(True)
        info.pack_start(plot, False, False, 4)

        actions = Gtk.Box(spacing=8)
        kind = data.get("kind")
        episodes = data.get("episodes") or []
        self._current_episodes = episodes

        unique_url = data.get("uniqueUrl") or data.get("url")
        history = self.db.get_watch_progress(unique_url)
        hist_map = {h["episode_key"]: h for h in history}

        if kind in ("movie", "live"):
            is_live = (kind == "live") or (str(data.get("type") or "").lower() == "live")
            h = None if is_live else hist_map.get("movie")
            play_label = f"Resume ({fmt_time(h['position_sec'])})" if h and h["position_sec"] > 10 else ("Watch Live" if is_live else "Play")
            play_btn = Gtk.Button(label=play_label)
            play_btn.get_style_context().add_class("cs-btn-primary")
            play_btn.connect("clicked", lambda *_: self._play_stream(data["apiName"], data.get("dataUrl") or data["url"], {
                "unique_url": unique_url,
                "episode_key": "movie",
                "title": data["name"],
                "api_name": data["apiName"],
                "url": data["url"],
                "poster_url": data.get("posterUrl") or "",
                "kind": kind,
                "media_type": data.get("type") or "",
                "year": data.get("year"),
                "sync_data": data.get("syncData") or {},
                "has_next_ep": False,
            }, start_pos=(h["position_sec"] if h else 0.0)))
            actions.pack_start(play_btn, False, False, 0)

            if not is_live:
                dl_btn = Gtk.Button(label="Download")
                dl_btn.get_style_context().add_class("cs-btn-secondary")
                dl_btn.connect("clicked", lambda *_: self._download_stream(data["apiName"], data.get("dataUrl") or data["url"], data["name"], None, None, None))
                actions.pack_start(dl_btn, False, False, 0)
        elif episodes:
            play_btn = Gtk.Button(label="Play Ep 1" if not history else "Continue Watching")
            play_btn.get_style_context().add_class("cs-btn-primary")

            def play_latest_or_first(*_):
                target_idx = 0
                if history:
                    last_key = history[0]["episode_key"]
                    for i, ep in enumerate(episodes):
                        if (ep.get("data") or str(i)) == last_key:
                            target_idx = i
                            break
                self._play_episode_index(target_idx)

            play_btn.connect("clicked", play_latest_or_first)
            actions.pack_start(play_btn, False, False, 0)

            dl_all_btn = Gtk.Button(label="Download All Episodes")
            dl_all_btn.get_style_context().add_class("cs-btn-secondary")
            dl_all_btn.connect("clicked", lambda *_: self._batch_download_episodes(data, episodes))
            actions.pack_start(dl_all_btn, False, False, 0)

        # Minimal themed Library selector pill + popover
        actions.pack_start(self._make_library_selector(unique_url, data), False, False, 0)

        # Trailer button if present
        trailers = data.get("trailers") or []
        if trailers and self.db.get_setting("show_trailers", "1") == "1":
            tr_btn = Gtk.Button(label="Trailer")
            tr_btn.get_style_context().add_class("cs-btn-secondary")
            tr_btn.connect("clicked", lambda *_: self._play_trailer(trailers[0], data.get("name") or "Trailer"))
            actions.pack_start(tr_btn, False, False, 0)

        info.pack_start(actions, False, False, 6)
        hero.pack_start(info, True, True, 0)

        bg_url = data.get("backgroundPosterUrl")
        self._attach_hero_backdrop(
            hero,
            bg_url or data.get("posterUrl") or "",
            is_fallback=not bool(bg_url),
            headers=data.get("posterHeaders"),
        )
        self.det_body.pack_start(hero, False, False, 0)

        if kind == "movie" and (data.get("dataUrl") or data.get("url")):
            self._schedule_movie_prefetch(data["apiName"], data.get("dataUrl") or data["url"])
        elif episodes:
            pref_idx = 0
            if history:
                lk = history[0]["episode_key"]
                for i, ep in enumerate(episodes):
                    if (ep.get("data") or str(i)) == lk:
                        pref_idx = i
                        break
            pref_ep = episodes[pref_idx]
            if pref_ep.get("data"):
                self._schedule_movie_prefetch(data["apiName"], pref_ep["data"])

        # Director, Crew & Cast cards with portraits (above Episodes)
        actors = data.get("actors") or []
        if actors and self.db.get_setting("show_cast_panel", "1") == "1":
            crew_keywords = ("director", "creator", "writer", "producer")
            sorted_people = sorted(
                actors,
                key=lambda a: (0 if any(k in (a.get("role") or "").lower() for k in crew_keywords) else 1),
            )
            ac_title = Gtk.Label(label="Director, Crew & Cast")
            ac_title.set_xalign(0)
            ac_title.get_style_context().add_class("cs-section-title")
            self.det_body.pack_start(ac_title, False, False, 0)

            psc = Gtk.ScrolledWindow()
            psc.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
            psc.set_min_content_height(194)
            phb = Gtk.Box(spacing=10)
            for person in sorted_people[:20]:
                phb.pack_start(self._make_person_card(person), False, False, 0)
            psc.add(phb)
            self.det_body.pack_start(psc, False, False, 0)

        # Episodes list grouped cleanly by Season (or 50-ep pages for giant single-season series)
        if episodes:
            season_names = {}
            for sn in (data.get("seasonNames") or []):
                s_id = sn.get("season")
                s_nm = (sn.get("name") or "").strip()
                if s_id is not None and s_nm:
                    season_names[int(s_id)] = s_nm

            by_season = OrderedDict()
            for idx, ep in enumerate(episodes):
                s_val = ep.get("season")
                s_key = int(s_val) if s_val is not None else 1
                by_season.setdefault(s_key, []).append((idx, ep))

            groups = []
            if len(by_season) > 1:
                for s_key, items_list in by_season.items():
                    label = season_names.get(s_key) or f"Season {s_key}"
                    groups.append((label, items_list))
            elif len(episodes) > 50:
                indexed = list(enumerate(episodes))
                for start in range(0, len(indexed), 50):
                    chunk = indexed[start:start + 50]
                    groups.append((f"Episodes {start + 1}–{start + len(chunk)}", chunk))
            else:
                groups.append(("Episodes", list(enumerate(episodes))))

            last_played_key = history[0]["episode_key"] if history else None
            default_g_idx = 0
            if last_played_key:
                for g_i, (_lbl, g_eps) in enumerate(groups):
                    if any((ep.get("data") or str(orig_i)) == last_played_key for orig_i, ep in g_eps):
                        default_g_idx = g_i
                        break

            ep_hdr = Gtk.Box(spacing=10)
            ep_title = Gtk.Label()
            ep_title.set_xalign(0)
            ep_title.get_style_context().add_class("cs-section-title")
            ep_hdr.pack_start(ep_title, True, True, 0)

            season_btn = None
            season_lbl = None
            if len(groups) > 1:
                season_btn = Gtk.Button()
                season_btn.set_valign(Gtk.Align.CENTER)
                season_btn.get_style_context().add_class("cs-lib-pill")
                sb_inner = Gtk.Box(spacing=6)
                sb_inner.pack_start(Gtk.Image.new_from_icon_name("view-list-symbolic", Gtk.IconSize.MENU), False, False, 0)
                season_lbl = Gtk.Label()
                sb_inner.pack_start(season_lbl, False, False, 0)
                sb_inner.pack_start(Gtk.Image.new_from_icon_name("pan-down-symbolic", Gtk.IconSize.MENU), False, False, 0)
                season_btn.add(sb_inner)
                ep_hdr.pack_end(season_btn, False, False, 0)

            self.det_body.pack_start(ep_hdr, False, False, 0)
            ep_list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            self.det_body.pack_start(ep_list_box, False, False, 0)

            active_group = [default_g_idx]

            def render_group(g_idx: int):
                active_group[0] = g_idx
                g_label, g_eps = groups[g_idx]
                ep_title.set_text(f"{g_label} ({len(g_eps)})" if len(groups) > 1 else f"Episodes ({len(g_eps)})")
                if season_lbl is not None:
                    season_lbl.set_text(g_label)
                for ch in ep_list_box.get_children():
                    ep_list_box.remove(ch)

                for idx, ep in g_eps:
                    row = Gtk.Box(spacing=10)
                    row.get_style_context().add_class("cs-ep-row")
                    ep_key = ep.get("data") or str(idx)
                    if ep_key == last_played_key:
                        row.get_style_context().add_class("cs-ep-row-active")
                    s_num = f"S{ep['season']}" if ep.get("season") is not None else ""
                    e_num = f"E{ep['episode']}" if ep.get("episode") is not None else f"#{idx + 1}"
                    dub = f" [{ep['dubStatus']}]" if ep.get("dubStatus") and ep.get("dubStatus") != "None" else ""
                    ep_label = f"{s_num}{e_num}{dub} — {ep.get('name') or 'Episode'}"

                    text_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
                    lbl = Gtk.Label(label=ep_label)
                    lbl.set_xalign(0)
                    lbl.set_ellipsize(Pango.EllipsizeMode.END)
                    text_col.pack_start(lbl, False, False, 0)

                    sub_bits = []
                    date_str = format_episode_date(ep.get("date"))
                    if date_str:
                        sub_bits.append(date_str)
                    if ep.get("runTime"):
                        mins = int(ep["runTime"] // 60) if ep["runTime"] > 180 else int(ep["runTime"])
                        if mins > 0:
                            sub_bits.append(f"{mins}m")
                    if sub_bits:
                        sub_lbl = Gtk.Label(label=" • ".join(sub_bits))
                        sub_lbl.set_xalign(0)
                        sub_lbl.get_style_context().add_class("cs-ep-date")
                        text_col.pack_start(sub_lbl, False, False, 0)

                    row.pack_start(text_col, True, True, 0)

                    if ep_key in hist_map and hist_map[ep_key]["position_sec"] > 5:
                        prefix = "Last • " if ep_key == last_played_key else "Resume • "
                        prog_lbl = Gtk.Label(label=f"{prefix}{fmt_time(hist_map[ep_key]['position_sec'])}")
                        prog_lbl.get_style_context().add_class("cs-ep-progress-pill")
                        row.pack_start(prog_lbl, False, False, 0)

                    pbtn = Gtk.Button(label="Play")
                    pbtn.get_style_context().add_class("cs-btn-primary")
                    pbtn.connect("clicked", lambda *_, i=idx: self._play_episode_index(i))
                    row.pack_start(pbtn, False, False, 0)

                    dbtn = Gtk.Button(label="Download")
                    dbtn.get_style_context().add_class("cs-btn-secondary")
                    dbtn.connect(
                        "clicked",
                        lambda *_, e=ep: self._download_stream(
                            data["apiName"], e["data"], data["name"], e.get("name"), e.get("season"), e.get("episode")
                        ),
                    )
                    row.pack_start(dbtn, False, False, 0)
                    ep_list_box.pack_start(row, False, False, 0)
                ep_list_box.show_all()

            if season_btn is not None:
                def open_season_pop(*_):
                    pop = Gtk.Popover.new(season_btn)
                    pop.get_style_context().add_class("cs-popover")
                    sc = Gtk.ScrolledWindow()
                    sc.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
                    sc.set_min_content_width(210)
                    sc.set_max_content_height(320)
                    sc.set_propagate_natural_height(True)
                    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
                    box.set_margin_top(6)
                    box.set_margin_bottom(6)
                    box.set_margin_start(6)
                    box.set_margin_end(6)
                    for g_i, (g_lbl, g_eps) in enumerate(groups):
                        b = Gtk.Button(label=f"{g_lbl}  ({len(g_eps)} eps)")
                        b.set_relief(Gtk.ReliefStyle.NONE)
                        b.get_children()[0].set_xalign(0)
                        b.get_style_context().add_class("cs-pop-item")
                        if g_i == active_group[0]:
                            b.get_style_context().add_class("cs-pop-item-active")
                        b.connect("clicked", lambda *_, gi=g_i, p=pop: (p.popdown(), render_group(gi)))
                        box.pack_start(b, False, False, 0)
                    sc.add(box)
                    pop.add(sc)
                    pop.show_all()
                    pop.popup()

                season_btn.connect("clicked", open_season_pop)

            render_group(default_g_idx)

        # Recommendations
        recs = data.get("recommendations") or []
        if recs:
            rc_title = Gtk.Label(label="Recommendations")
            rc_title.set_xalign(0)
            rc_title.get_style_context().add_class("cs-section-title")
            self.det_body.pack_start(rc_title, False, False, 0)
            sc = Gtk.ScrolledWindow()
            sc.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
            sc.set_min_content_height(316)
            hb = Gtk.Box(spacing=10)
            for r in recs[:20]:
                hb.pack_start(self._make_media_card(r), False, False, 0)
            sc.add(hb)
            self.det_body.pack_start(sc, False, False, 0)

        self.det_body.show_all()

    def _play_episode_index(self, idx: int):
        if not self._current_details or not (0 <= idx < len(self._current_episodes)):
            return
        self._current_ep_idx = idx
        data = self._current_details
        ep = self._current_episodes[idx]
        unique_url = data.get("uniqueUrl") or data.get("url")
        ep_key = ep.get("data") or str(idx)
        history = {h["episode_key"]: h for h in self.db.get_watch_progress(unique_url)}
        start_pos = history[ep_key]["position_sec"] if ep_key in history else 0.0
        ep_title = ep.get("name") or f"S{ep.get('season') or 1}E{ep.get('episode') or idx + 1}"
        if self.root_stack.get_visible_child_name() == "player":
            self.player_box.show_loading_state(f"{data['name']} — {ep_title}", f"Loading {ep_title}...")
        ep_items = [
            {
                "idx": i,
                "label": e.get("name") or f"S{e.get('season') or 1}E{e.get('episode') or i + 1}",
            }
            for i, e in enumerate(self._current_episodes)
        ]
        self._play_stream(
            data["apiName"],
            ep["data"],
            {
                "unique_url": unique_url,
                "episode_key": ep_key,
                "title": data["name"],
                "episode_name": ep_title,
                "season": ep.get("season"),
                "episode": ep.get("episode"),
                "api_name": data["apiName"],
                "url": data["url"],
                "poster_url": data.get("posterUrl") or "",
                "kind": data.get("kind") or "series",
                "media_type": data.get("type") or "",
                "year": data.get("year"),
                "sync_data": data.get("syncData") or {},
                "has_prev_ep": idx > 0,
                "has_next_ep": (idx + 1) < len(self._current_episodes),
                "current_ep_idx": idx,
                "episodes": ep_items,
            },
            start_pos=start_pos,
        )

    def _prefetch_next_episode(self):
        if not self._current_details or not self._current_episodes:
            return
        nxt = self._current_ep_idx + 1
        if 0 <= nxt < len(self._current_episodes):
            ep = self._current_episodes[nxt]
            if ep.get("data"):
                self._schedule_movie_prefetch(self._current_details["apiName"], ep["data"])

    def _player_episode_nav(self, delta: int):
        new_idx = self._current_ep_idx + delta
        if 0 <= new_idx < len(self._current_episodes):
            self._play_episode_index(new_idx)
        elif delta > 0:
            self.player_box.stop_playback()
            self._exit_player()

    def _resolve_yt_dlp_stream(self, url: str) -> str:
        yt_bin = shutil.which("yt-dlp")
        if not yt_bin:
            return ""
        try:
            proc = subprocess.run(
                [yt_bin, "-f", "best[height<=1080][ext=mp4]/best[height<=1080]/best", "-g", url],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode == 0:
                lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip().startswith("http")]
                if lines:
                    return lines[0]
        except Exception:
            pass
        return ""

    def _play_trailer(self, trailer: dict, title: str):
        self.set_status("Loading trailer...")

        def worker():
            try:
                t_url = (trailer.get("url") or "").strip()
                links, subs = [], []
                if trailer.get("raw") and t_url:
                    links = [{"source": "Trailer", "name": title, "url": t_url, "referer": trailer.get("referer") or "", "headers": trailer.get("headers") or {}}]
                else:
                    try:
                        res = self.bridge.call("extract_url", {"url": t_url, "referer": trailer.get("referer")}, timeout=15)
                        links = res.get("links") or []
                        subs = res.get("subtitles") or []
                    except Exception:
                        links = []
                    if not links and t_url:
                        direct_u = self._resolve_yt_dlp_stream(t_url)
                        if direct_u:
                            links = [{"source": "Trailer (YouTube)", "name": title, "url": direct_u, "referer": "", "headers": {}}]
                if not links and t_url:
                    GLib.idle_add(lambda: (webbrowser.open(t_url), self.set_status("Opened trailer in browser.")) and False)
                    return
                if not links:
                    self.set_status("No playable trailer stream found.")
                    return
                GLib.idle_add(lambda: self._enter_player({"title": f"{title} (Trailer)", "kind": "movie"}, links, subs, 0.0))
                self.set_status(f"Playing trailer: {title}")
            except Exception as exc:
                self.set_status(f"Trailer error: {exc}")

        threading.Thread(target=worker, daemon=True).start()

    def _schedule_movie_prefetch(self, api_name: str, data_url: str):
        if not api_name or not data_url:
            return
        pkey = (api_name, data_url)
        now = time.time()
        with self._prefetch_lock:
            existing = self._links_prefetch.get(pkey)
            if existing and (now - existing["ts"]) < 300:
                return
            entry = {
                "ts": now,
                "done": threading.Event(),
                "res": None,
                "err": None,
                "extra_links": [],
                "extra_subs": [],
                "on_extra": None,
            }
            self._links_prefetch[pkey] = entry
            while len(self._links_prefetch) > 10:
                self._links_prefetch.popitem(last=False)

        def on_extra(extra_links, extra_subs):
            with self._prefetch_lock:
                entry["extra_links"].extend(extra_links or [])
                entry["extra_subs"].extend(extra_subs or [])
                cb = entry.get("on_extra")
            if cb:
                cb(extra_links, extra_subs)

        def bg():
            try:
                entry["res"] = self.bridge.call(
                    "load_links",
                    {"provider": api_name, "data": data_url},
                    timeout=55,
                    on_extra=on_extra,
                )
            except Exception as exc:
                entry["err"] = exc
            finally:
                entry["done"].set()

        threading.Thread(target=bg, daemon=True).start()

    def _play_stream(self, api_name: str, data_url: str, meta: dict, start_pos: float = 0.0):
        self._play_seq += 1
        token = f"play_{self._play_seq}"
        meta = dict(meta or {})
        meta["playback_token"] = token
        self.set_status(f"Extracting links ({api_name})...")

        def on_extra(extra_links, extra_subs):
            GLib.idle_add(lambda: self.player_box.add_extra_links(token, extra_links, extra_subs) or False)

        def worker():
            try:
                res = None
                extra_l = []
                extra_s = []
                pkey = (api_name, data_url)
                pref = None
                with self._prefetch_lock:
                    cand = self._links_prefetch.get(pkey)
                    if cand and (time.time() - cand["ts"]) < 300:
                        pref = cand
                        cand["on_extra"] = on_extra

                if pref is not None:
                    pref["done"].wait(timeout=55)
                    if pref["res"] and (pref["res"].get("links") or []):
                        res = pref["res"]
                        with self._prefetch_lock:
                            extra_l = list(pref["extra_links"])
                            extra_s = list(pref["extra_subs"])

                if res is None:
                    res = self.bridge.call(
                        "load_links",
                        {"provider": api_name, "data": data_url},
                        timeout=55,
                        on_extra=on_extra,
                    )

                links = list(res.get("links") or []) + extra_l
                subs = list(res.get("subtitles") or []) + extra_s
                # Dedupe links/subs preserving priority order
                seen_u, dedup_l = set(), []
                for lk in links:
                    u = lk.get("url")
                    if u and u not in seen_u:
                        seen_u.add(u)
                        dedup_l.append(lk)
                links = dedup_l
                playable_links = [lk for lk in links if not is_unplayable_drm_link(lk)]
                if playable_links:
                    links = playable_links
                elif links and all(is_unplayable_drm_link(lk) for lk in links):
                    self.set_status("Stream uses Widevine/multi-key DRM unsupported on Linux mpv.")
                    return
                prio = self.db.get_setting("source_priority", "auto")
                if prio == "fast":
                    links.sort(key=lambda l: (1 if l.get("isDrm") else 0, 0 if int(l.get("quality") or 0) == 720 else (1 if int(l.get("quality") or 0) in (480, 1080) else 2)))
                elif prio == "hls":
                    links.sort(key=lambda l: (1 if l.get("isDrm") else 0, 0 if l.get("isM3u8") else 1, -int(l.get("quality") or 0)))
                else:
                    links.sort(key=lambda l: 1 if l.get("isDrm") else 0)
                if not links:
                    self.set_status("No playable links found.")
                    return
                if token != f"play_{self._play_seq}":
                    return
                GLib.idle_add(lambda: (token == f"play_{self._play_seq}") and self._enter_player(meta, links, subs, start_pos) and False)
                self.set_status(f"Playing {meta.get('title', '')}")
            except Exception as exc:
                self.set_status(f"Extract error: {exc}")

        threading.Thread(target=worker, daemon=True).start()

    def _enter_player(self, meta: dict, links: list, subs: list, start_pos: float):
        self.root_stack.set_visible_child_name("player")
        self.player_box.video_area.queue_draw()
        GLib.idle_add(lambda: self.player_box.play_media(meta, links, subs, start_pos) or False)

    def _exit_player(self):
        self.root_stack.set_visible_child_name("shell")
        self._refresh_continue_watching_home()
        self._reset_idle_status()

    def _format_download_link_label(self, lk: dict) -> str:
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

    def _get_download_dir(self) -> str:
        custom = (self.db.get_setting("download_dir", "") or "").strip()
        if custom:
            try:
                os.makedirs(custom, exist_ok=True)
                return custom
            except Exception:
                pass
        os.makedirs(DOWNLOADS_DIR, exist_ok=True)
        return DOWNLOADS_DIR

    def _enqueue_selected_download(self, api_name: str, title: str, ep_name, season, episode, link: dict, sub: dict = None):
        ext = ".ts" if link.get("isM3u8") else ".mp4"
        base_dl_dir = self._get_download_dir()
        folder = os.path.join(base_dl_dir, sanitize_filename(title))
        s_tag = f"S{int(season):02d}" if season is not None else ""
        e_tag = f"E{int(episode):02d}" if episode is not None else ""
        ep_part = f"_{s_tag}{e_tag}_{sanitize_filename(ep_name or '')}" if (s_tag or e_tag or ep_name) else ""
        dest = os.path.join(folder, f"{sanitize_filename(title)}{ep_part}{ext}")
        sub_url = sub.get("url") if isinstance(sub, dict) else sub
        sub_headers = sub.get("headers") if isinstance(sub, dict) else None
        self.downloader.enqueue(
            title=title,
            episode_name=ep_name or "",
            season=season,
            episode=episode,
            api_name=api_name,
            source_url=link["url"],
            file_path=dest,
            headers={**(link.get("headers") or {}), **({"Referer": link["referer"]} if link.get("referer") else {})},
            is_m3u8=bool(link.get("isM3u8")),
            subtitle_url=sub_url,
            subtitle_headers=sub_headers,
        )
        self.set_status(f"Downloading: {os.path.basename(dest)}")

    def _download_stream(self, api_name: str, data_url: str, title: str, ep_name, season, episode):
        self._open_download_dialog(api_name, data_url, title, ep_name, season, episode)

    def _open_download_dialog(self, api_name: str, data_url: str, title: str, ep_name, season, episode):
        ep_label = ""
        if season is not None and episode is not None:
            ep_label = f"S{int(season):02d}E{int(episode):02d}"
            if ep_name:
                ep_label += f" — {ep_name}"
        elif ep_name:
            ep_label = ep_name

        dlg = Gtk.Dialog(title="Download Options", transient_for=self, flags=0)
        dlg.set_default_size(560, 480)
        cancel_btn = dlg.add_button("Cancel", Gtk.ResponseType.CANCEL)
        dl_btn = dlg.add_button("Download", Gtk.ResponseType.OK)
        dl_btn.get_style_context().add_class("cs-btn-primary")
        dl_btn.set_sensitive(False)

        area = dlg.get_content_area()
        area.set_spacing(10)
        area.set_margin_top(14)
        area.set_margin_bottom(10)
        area.set_margin_start(16)
        area.set_margin_end(16)

        hdr_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        t_lbl = Gtk.Label(label=title)
        t_lbl.set_xalign(0)
        t_lbl.set_ellipsize(3)
        t_lbl.get_style_context().add_class("cs-card-title")
        hdr_box.pack_start(t_lbl, False, False, 0)
        if ep_label:
            e_lbl = Gtk.Label(label=ep_label)
            e_lbl.set_xalign(0)
            e_lbl.set_ellipsize(3)
            e_lbl.get_style_context().add_class("cs-muted")
            hdr_box.pack_start(e_lbl, False, False, 0)
        area.pack_start(hdr_box, False, False, 0)

        status_row = Gtk.Box(spacing=8)
        spin = Gtk.Spinner()
        spin.start()
        status_lbl = Gtk.Label(label=f"Fetching sources & subtitles ({api_name})...")
        status_lbl.set_xalign(0)
        status_lbl.get_style_context().add_class("cs-muted")
        status_row.pack_start(spin, False, False, 0)
        status_row.pack_start(status_lbl, True, True, 0)
        area.pack_start(status_row, False, False, 0)

        src_hdr = Gtk.Label(label="Video Source (0)")
        src_hdr.set_xalign(0)
        src_hdr.get_style_context().add_class("cs-section-title")
        area.pack_start(src_hdr, False, False, 0)

        src_sc = Gtk.ScrolledWindow()
        src_sc.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        src_sc.set_min_content_height(175)
        src_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        src_sc.add(src_box)
        area.pack_start(src_sc, True, True, 0)

        sub_hdr = Gtk.Label(label="Subtitle (0)")
        sub_hdr.set_xalign(0)
        sub_hdr.get_style_context().add_class("cs-section-title")
        area.pack_start(sub_hdr, False, False, 0)

        sub_sc = Gtk.ScrolledWindow()
        sub_sc.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        sub_sc.set_min_content_height(115)
        sub_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        sub_sc.add(sub_box)
        area.pack_start(sub_sc, False, False, 0)

        state = {
            "closed": False,
            "links": [],
            "seen_l": set(),
            "src_group": None,
            "selected_link": None,
            "subs": [],
            "seen_s": set(),
            "sub_group": None,
            "selected_sub": None,
            "sub_auto_picked": False,
        }

        no_sub_rb = Gtk.RadioButton.new_with_label_from_widget(None, "No Subtitle")
        no_sub_rb.get_style_context().add_class("cs-dl-row")
        no_sub_rb.connect("toggled", lambda rb: rb.get_active() and state.__setitem__("selected_sub", None))
        state["sub_group"] = no_sub_rb
        sub_box.pack_start(no_sub_rb, False, False, 0)

        def append_links_subs(new_links, new_subs):
            if state["closed"]:
                return False
            for lk in (new_links or []):
                u = lk.get("url")
                if not u or u in state["seen_l"]:
                    continue
                state["seen_l"].add(u)
                state["links"].append(lk)
                rb = Gtk.RadioButton.new_from_widget(state["src_group"])
                if state["src_group"] is None:
                    state["src_group"] = rb
                    state["selected_link"] = lk
                    rb.set_active(True)
                    dl_btn.set_sensitive(True)
                rb.get_style_context().add_class("cs-dl-row")

                row_box = Gtk.Box(spacing=8)
                lbl = Gtk.Label(label=self._format_download_link_label(lk))
                lbl.set_xalign(0)
                lbl.set_line_wrap(True)
                lbl.set_line_wrap_mode(2)
                row_box.pack_start(lbl, True, True, 0)

                fmt_tag = Gtk.Label(label="HLS" if lk.get("isM3u8") else "MP4")
                fmt_tag.get_style_context().add_class("cs-prov-lang-badge")
                row_box.pack_end(fmt_tag, False, False, 0)
                rb.add(row_box)
                rb.connect("toggled", lambda btn, item=lk: btn.get_active() and state.__setitem__("selected_link", item))
                src_box.pack_start(rb, False, False, 0)

            for sb in (new_subs or []):
                u = sb.get("url")
                if not u or u in state["seen_s"]:
                    continue
                state["seen_s"].add(u)
                state["subs"].append(sb)
                lang = sb.get("lang") or f"Subtitle {len(state['subs'])}"
                srb = Gtk.RadioButton.new_from_widget(state["sub_group"])
                srb.get_style_context().add_class("cs-dl-row")
                slbl = Gtk.Label(label=lang)
                slbl.set_xalign(0)
                slbl.set_line_wrap(True)
                slbl.set_line_wrap_mode(2)
                srb.add(slbl)
                srb.connect("toggled", lambda btn, sub_obj=sb: btn.get_active() and state.__setitem__("selected_sub", sub_obj))
                sub_box.pack_start(srb, False, False, 0)
                pref_sub = self.db.get_setting("sub_lang", "en")
                if not state["sub_auto_picked"] and self.db.get_setting("download_subtitles", "1") == "1" and (sub_lang_matches(lang, pref_sub) or len(state["subs"]) == 1):
                    state["sub_auto_picked"] = True
                    state["selected_sub"] = sb
                    srb.set_active(True)

            src_hdr.set_text(f"Video Source ({len(state['links'])})")
            sub_hdr.set_text(f"Subtitle ({len(state['subs'])})")
            src_box.show_all()
            sub_box.show_all()
            return False

        def on_extra(extra_links, extra_subs):
            GLib.idle_add(lambda: append_links_subs(extra_links, extra_subs))

        def finish_fetch(msg: str = ""):
            if state["closed"]:
                return False
            spin.stop()
            spin.hide()
            if msg:
                status_lbl.set_text(msg)
            elif state["links"]:
                status_lbl.set_text("Select source and subtitle, then click Download.")
            else:
                status_lbl.set_text("No downloadable stream found.")
            return False

        def worker():
            try:
                res = None
                extra_l = []
                extra_s = []
                pkey = (api_name, data_url)
                pref = None
                with self._prefetch_lock:
                    cand = self._links_prefetch.get(pkey)
                    if cand and (time.time() - cand["ts"]) < 300:
                        pref = cand
                        cand["on_extra"] = on_extra

                if pref is not None:
                    pref["done"].wait(timeout=55)
                    if pref["res"] and (pref["res"].get("links") or []):
                        res = pref["res"]
                        with self._prefetch_lock:
                            extra_l = list(pref["extra_links"])
                            extra_s = list(pref["extra_subs"])

                if res is None:
                    res = self.bridge.call(
                        "load_links",
                        {"provider": api_name, "data": data_url},
                        timeout=60,
                        on_extra=on_extra,
                    )

                links = list((res or {}).get("links") or []) + extra_l
                subs = list((res or {}).get("subtitles") or []) + extra_s
                GLib.idle_add(lambda: (append_links_subs(links, subs), finish_fetch()) and False)
            except Exception as exc:
                GLib.idle_add(lambda e=str(exc): finish_fetch(f"Error loading sources: {e}"))

        def on_response(_dlg, resp_id):
            state["closed"] = True
            if resp_id == Gtk.ResponseType.OK and state["selected_link"]:
                self._enqueue_selected_download(
                    api_name,
                    title,
                    ep_name,
                    season,
                    episode,
                    state["selected_link"],
                    state["selected_sub"],
                )
            dlg.destroy()

        dlg.connect("response", on_response)
        dlg.show_all()
        threading.Thread(target=worker, daemon=True).start()

    def _download_stream_sync(self, api_name: str, data_url: str, title: str, ep_name, season, episode):
        try:
            res = self.bridge.call("load_links", {"provider": api_name, "data": data_url}, timeout=60)
            links = res.get("links") or []
            subs = res.get("subtitles") or []
            if not links:
                self.set_status("No downloadable stream found.")
                return
            self._enqueue_selected_download(api_name, title, ep_name, season, episode, links[0], subs[0] if subs else None)
        except Exception as exc:
            self.set_status(f"Download failed: {exc}")

    def _batch_download_episodes(self, data: dict, episodes: list):
        self.set_status(f"Queueing {len(episodes)} episode(s)...")

        def worker():
            for ep in episodes:
                self._download_stream_sync(data["apiName"], ep["data"], data["name"], ep.get("name"), ep.get("season"), ep.get("episode"))

        threading.Thread(target=worker, daemon=True).start()

    # ---------------- LIBRARY PAGE ----------------
    def _build_library_page(self):
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        bar = Gtk.Box(spacing=10)
        bar.get_style_context().add_class("cs-topbar")
        self.lib_filter_idx = 0
        self.lib_filter_options = [("continue", "Continue Watching")] + list(WATCH_TYPE_LABELS[:-1])

        hdr_left = Gtk.Box(spacing=8)
        hdr_left.pack_start(Gtk.Image.new_from_icon_name("user-bookmarks-symbolic", Gtk.IconSize.MENU), False, False, 0)
        hdr_title = Gtk.Label(label="Library")
        hdr_title.get_style_context().add_class("cs-card-title")
        hdr_title.set_margin_top(0)
        self.lib_count_lbl = Gtk.Label(label="0 items")
        self.lib_count_lbl.get_style_context().add_class("cs-count-pill")
        hdr_left.pack_start(hdr_title, False, False, 0)
        hdr_left.pack_start(self.lib_count_lbl, False, False, 0)
        bar.pack_start(hdr_left, False, False, 0)

        self.lib_clear_btn = Gtk.Button(label="Clear History")
        self.lib_clear_btn.set_relief(Gtk.ReliefStyle.NONE)
        self.lib_clear_btn.get_style_context().add_class("cs-history-clear")
        self.lib_clear_btn.connect(
            "clicked",
            lambda *_: (self.db.clear_watch_history(), self._refresh_library(), self._refresh_continue_watching_home()),
        )
        self.lib_clear_btn.set_no_show_all(True)

        ref_btn = Gtk.Button()
        ref_btn.get_style_context().add_class("cs-toolbar-btn")
        rb = Gtk.Box(spacing=5)
        rb.pack_start(Gtk.Image.new_from_icon_name("view-refresh-symbolic", Gtk.IconSize.MENU), False, False, 0)
        rb.pack_start(Gtk.Label(label="Refresh"), False, False, 0)
        ref_btn.add(rb)
        ref_btn.connect("clicked", lambda *_: self._refresh_library())

        bar.pack_end(ref_btn, False, False, 0)
        bar.pack_end(self.lib_clear_btn, False, False, 0)
        outer.pack_start(bar, False, False, 0)

        # Clean Library filter tabs with live item counts
        tabs_sc = Gtk.ScrolledWindow()
        tabs_sc.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        tabs_sc.set_margin_top(10)
        tabs_sc.set_margin_start(16)
        tabs_sc.set_margin_end(16)
        self.lib_tabs_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        tabs_sc.add(self.lib_tabs_box)
        outer.pack_start(tabs_sc, False, False, 0)

        self.lib_stack = Gtk.Stack()
        self.lib_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.lib_stack.set_transition_duration(120)

        sc = Gtk.ScrolledWindow()
        self.lib_flow = Gtk.FlowBox()
        self.lib_flow.set_valign(Gtk.Align.START)
        self.lib_flow.set_max_children_per_line(10)
        self.lib_flow.set_selection_mode(Gtk.SelectionMode.NONE)
        self.lib_flow.set_row_spacing(12)
        self.lib_flow.set_column_spacing(12)
        self.lib_flow.set_margin_top(14)
        self.lib_flow.set_margin_bottom(24)
        self.lib_flow.set_margin_start(16)
        self.lib_flow.set_margin_end(16)
        sc.add(self.lib_flow)
        self.lib_stack.add_named(sc, "grid")

        empty_wrap = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        empty_wrap.set_valign(Gtk.Align.CENTER)
        empty_wrap.set_halign(Gtk.Align.CENTER)
        empty_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        empty_card.get_style_context().add_class("cs-panel")
        empty_card.set_size_request(360, -1)
        e_icon = Gtk.Image.new_from_icon_name("user-bookmarks-symbolic", Gtk.IconSize.DIALOG)
        self.lib_empty_title = Gtk.Label(label="Your Library is Empty")
        self.lib_empty_title.get_style_context().add_class("cs-section-title")
        self.lib_empty_hint = Gtk.Label(label="Open any movie or series and tap the Library button to organize it here.")
        self.lib_empty_hint.set_line_wrap(True)
        self.lib_empty_hint.set_justify(Gtk.Justification.CENTER)
        self.lib_empty_hint.get_style_context().add_class("cs-muted")
        browse_btn = Gtk.Button(label="Browse Home")
        browse_btn.set_halign(Gtk.Align.CENTER)
        browse_btn.get_style_context().add_class("cs-btn-primary")
        browse_btn.connect("clicked", lambda *_: self.show_page("home"))
        empty_card.pack_start(e_icon, False, False, 4)
        empty_card.pack_start(self.lib_empty_title, False, False, 0)
        empty_card.pack_start(self.lib_empty_hint, False, False, 0)
        empty_card.pack_start(browse_btn, False, False, 4)
        empty_wrap.pack_start(empty_card, False, False, 0)
        self.lib_stack.add_named(empty_wrap, "empty")

        outer.pack_start(self.lib_stack, True, True, 0)
        return outer

    def _select_lib_tab(self, idx: int):
        self.lib_filter_idx = idx
        self._refresh_library()

    def _rebuild_library_tabs(self, counts: dict):
        for ch in self.lib_tabs_box.get_children():
            self.lib_tabs_box.remove(ch)
        for idx, (fid, flabel) in enumerate(self.lib_filter_options):
            cnt = counts.get(fid, 0)
            txt = f"{flabel} ({cnt})" if cnt > 0 else flabel
            b = Gtk.Button(label=txt)
            b.set_relief(Gtk.ReliefStyle.NONE)
            b.get_style_context().add_class("cs-cat-tab-active" if idx == self.lib_filter_idx else "cs-cat-tab")
            b.connect("clicked", lambda *_, i=idx: self._select_lib_tab(i))
            self.lib_tabs_box.pack_start(b, False, False, 0)
        self.lib_tabs_box.show_all()

    def _refresh_library(self):
        counts = self.db.get_library_counts()
        self._rebuild_library_tabs(counts)
        for ch in self.lib_flow.get_children():
            self.lib_flow.remove(ch)

        idx = self.lib_filter_idx
        fid, flabel = self.lib_filter_options[idx]
        if idx <= 0:
            rows = self.db.list_continue_watching(60)
            self.lib_clear_btn.set_visible(len(rows) > 0)
            for r in rows:
                card = {
                    "name": r["title"],
                    "url": r["url"],
                    "unique_url": r["unique_url"],
                    "apiName": r["api_name"],
                    "posterUrl": r["poster_url"],
                    "type": r["episode_name"] or fmt_time(r["position_sec"]),
                }
                self.lib_flow.add(self._make_media_card(card, continue_watching=True))
        else:
            self.lib_clear_btn.hide()
            rows = self.db.list_library(fid)
            for r in rows:
                card = {
                    "name": r["title"],
                    "url": r["url"],
                    "apiName": r["api_name"],
                    "posterUrl": r["poster_url"],
                    "type": r["media_type"],
                    "_library_row": r,
                }
                self.lib_flow.add(self._make_media_card(card))

        n = len(rows)
        self.lib_count_lbl.set_text(f"{n} item" if n == 1 else f"{n} items")
        if n == 0:
            self.lib_empty_title.set_text(f"No items in {flabel}")
            self.lib_stack.set_visible_child_name("empty")
            self.lib_stack.get_child_by_name("empty").show_all()
        else:
            self.lib_flow.show_all()
            self.lib_stack.set_visible_child_name("grid")

    # ---------------- DOWNLOADS PAGE ----------------
    def _build_downloads_page(self):
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        bar = Gtk.Box(spacing=8)
        bar.get_style_context().add_class("cs-topbar")
        lbl = Gtk.Label(label=f"Downloads Folder: {DOWNLOADS_DIR}")
        lbl.set_xalign(0)
        lbl.get_style_context().add_class("cs-muted")
        ref = Gtk.Button(label="Refresh")
        ref.get_style_context().add_class("cs-btn-secondary")
        ref.connect("clicked", lambda *_: self._refresh_downloads())
        bar.pack_start(lbl, True, True, 0)
        bar.pack_end(ref, False, False, 0)
        outer.pack_start(bar, False, False, 0)

        sc = Gtk.ScrolledWindow()
        self.dl_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.dl_box.set_margin_top(14)
        self.dl_box.set_margin_start(16)
        self.dl_box.set_margin_end(16)
        sc.add(self.dl_box)
        outer.pack_start(sc, True, True, 0)
        return outer

    def _on_download_update(self, _dl_id):
        if self.page_stack.get_visible_child_name() == "downloads":
            GLib.idle_add(self._refresh_downloads)

    def _refresh_downloads(self):
        for ch in self.dl_box.get_children():
            self.dl_box.remove(ch)
        rows = self.db.list_downloads()
        if not rows:
            lbl = Gtk.Label(label="No downloads yet.")
            lbl.get_style_context().add_class("cs-muted")
            self.dl_box.pack_start(lbl, False, False, 12)
        for r in rows:
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            card.get_style_context().add_class("cs-panel")

            top = Gtk.Box(spacing=8)
            title = r["title"] + (f" — {r['episode_name']}" if r.get("episode_name") else "")
            t_lbl = Gtk.Label(label=title)
            t_lbl.set_xalign(0)
            t_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            mb = (r.get("downloaded_bytes") or 0) / (1024 * 1024)
            st_lbl = Gtk.Label(label=f"{r['status'].upper()} • {mb:.1f} MB")
            st_lbl.get_style_context().add_class("cs-muted")
            top.pack_start(t_lbl, True, True, 0)
            top.pack_end(st_lbl, False, False, 0)
            card.pack_start(top, False, False, 0)

            pbar = Gtk.ProgressBar()
            pbar.set_fraction(min(1.0, max(0.0, float(r.get("progress") or 0.0))))
            card.pack_start(pbar, False, False, 0)

            btns = Gtk.Box(spacing=6)
            if r["status"] == "completed" and os.path.exists(r["file_path"]):
                play_b = Gtk.Button(label="Play Offline")
                play_b.get_style_context().add_class("cs-btn-primary")
                subs = [{"lang": "Local", "url": r["subtitle_path"]}] if r.get("subtitle_path") and os.path.exists(r["subtitle_path"]) else []
                play_b.connect("clicked", lambda *_, row=r, sb=subs: self._enter_player({"title": row["title"], "episode_name": row.get("episode_name")}, [{"source": "Offline", "name": "Local File", "url": row["file_path"], "headers": {}}], sb, 0.0))
                btns.pack_start(play_b, False, False, 0)
            elif r["status"] == "downloading":
                pause_b = Gtk.Button(label="Pause")
                pause_b.get_style_context().add_class("cs-btn-secondary")
                pause_b.connect("clicked", lambda *_, i=r["id"]: self.downloader.pause(i))
                btns.pack_start(pause_b, False, False, 0)
            else:
                res_b = Gtk.Button(label="Resume")
                res_b.get_style_context().add_class("cs-btn-secondary")
                res_b.connect("clicked", lambda *_, i=r["id"]: self.downloader.start(i))
                btns.pack_start(res_b, False, False, 0)

            del_b = Gtk.Button(label="Delete")
            del_b.get_style_context().add_class("cs-btn-danger")
            del_b.connect("clicked", lambda *_, i=r["id"]: self.downloader.cancel(i))
            btns.pack_start(del_b, False, False, 0)
            card.pack_start(btns, False, False, 0)
            self.dl_box.pack_start(card, False, False, 0)
        self.dl_box.show_all()
        return False

    # ---------------- EXTENSIONS PAGE ----------------
    def _build_extensions_page(self):
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        bar = Gtk.Box(spacing=8)
        bar.get_style_context().add_class("cs-topbar")

        self.repo_entry = Gtk.Entry()
        self.repo_entry.set_placeholder_text("Paste Cloudstream repo URL, cloudstreamrepo://, or shortcode (e.g. megarepo)...")
        self.repo_entry.get_style_context().add_class("cs-entry")
        self.repo_entry.connect("activate", lambda *_: self._add_repo())

        add_btn = Gtk.Button(label="Add Repo")
        add_btn.get_style_context().add_class("cs-btn-primary")
        add_btn.connect("clicked", lambda *_: self._add_repo())

        local_btn = Gtk.Button()
        local_btn.get_style_context().add_class("cs-toolbar-btn")
        lb_box = Gtk.Box(spacing=5)
        lb_box.pack_start(Gtk.Image.new_from_icon_name("folder-download-symbolic", Gtk.IconSize.MENU), False, False, 0)
        lb_box.pack_start(Gtk.Label(label="Local .cs3"), False, False, 0)
        local_btn.add(lb_box)
        local_btn.connect("clicked", lambda *_: self._install_local_cs3())

        bar.pack_start(self.repo_entry, True, True, 0)
        bar.pack_start(add_btn, False, False, 0)
        bar.pack_start(local_btn, False, False, 0)
        outer.pack_start(bar, False, False, 0)

        # Clean tab strip switching between Repositories Browser and Installed Plugins
        mode_bar = Gtk.Box(spacing=8)
        mode_bar.set_margin_top(10)
        mode_bar.set_margin_bottom(8)
        mode_bar.set_margin_start(16)
        mode_bar.set_margin_end(16)

        self.ext_tab_repos_btn = Gtk.Button(label="Repositories")
        self.ext_tab_repos_btn.set_relief(Gtk.ReliefStyle.NONE)
        self.ext_tab_repos_btn.get_style_context().add_class("cs-cat-tab-active")
        self.ext_tab_repos_btn.connect("clicked", lambda *_: self._switch_ext_tab("repos"))

        self.ext_tab_inst_btn = Gtk.Button(label="Installed")
        self.ext_tab_inst_btn.set_relief(Gtk.ReliefStyle.NONE)
        self.ext_tab_inst_btn.get_style_context().add_class("cs-cat-tab")
        self.ext_tab_inst_btn.connect("clicked", lambda *_: self._switch_ext_tab("installed"))

        mode_bar.pack_start(self.ext_tab_repos_btn, False, False, 0)
        mode_bar.pack_start(self.ext_tab_inst_btn, False, False, 0)
        outer.pack_start(mode_bar, False, False, 0)

        self.ext_stack = Gtk.Stack()
        self.ext_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.ext_stack.set_transition_duration(120)

        # --- Tab 1: Repositories Browser (clean sidebar + wide catalog) ---
        repos_split = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)

        left_sc = Gtk.ScrolledWindow()
        left_sc.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        left_sc.set_size_request(280, -1)
        left_sc.get_style_context().add_class("cs-ext-sidebar")
        self.repos_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        left_sc.add(self.repos_box)
        repos_split.pack_start(left_sc, False, False, 0)

        right_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        right_box.set_margin_top(12)
        right_box.set_margin_bottom(14)
        right_box.set_margin_start(14)
        right_box.set_margin_end(16)

        cat_hdr = Gtk.Box(spacing=10)
        self.ext_repo_title_lbl = Gtk.Label(label="Select a Repository")
        self.ext_repo_title_lbl.set_xalign(0)
        self.ext_repo_title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self.ext_repo_title_lbl.get_style_context().add_class("cs-section-title")
        self.ext_repo_title_lbl.set_margin_top(0)
        self.ext_repo_count_lbl = Gtk.Label(label="")
        self.ext_repo_count_lbl.get_style_context().add_class("cs-count-pill")
        self.ext_repo_count_lbl.set_no_show_all(True)

        self.ext_filter_entry = Gtk.Entry()
        self.ext_filter_entry.set_placeholder_text("Filter plugins...")
        self.ext_filter_entry.set_width_chars(22)
        self.ext_filter_entry.get_style_context().add_class("cs-entry")
        self.ext_filter_entry.connect("changed", lambda *_: self._render_repo_plugins())

        cat_hdr.pack_start(self.ext_repo_title_lbl, False, False, 0)
        cat_hdr.pack_start(self.ext_repo_count_lbl, False, False, 0)
        cat_hdr.pack_end(self.ext_filter_entry, False, False, 0)
        right_box.pack_start(cat_hdr, False, False, 0)

        right_sc = Gtk.ScrolledWindow()
        right_sc.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.repo_plugins_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        right_sc.add(self.repo_plugins_box)
        right_box.pack_start(right_sc, True, True, 0)
        repos_split.pack_start(right_box, True, True, 0)
        self.ext_stack.add_named(repos_split, "repos")

        # --- Tab 2: Installed Plugins (full width, search + toggle + clean remove) ---
        inst_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        inst_page.set_margin_top(10)
        inst_page.set_margin_bottom(16)
        inst_page.set_margin_start(16)
        inst_page.set_margin_end(16)

        inst_hdr = Gtk.Box(spacing=10)
        inst_t = Gtk.Label(label="Installed Extensions")
        inst_t.get_style_context().add_class("cs-section-title")
        inst_t.set_margin_top(0)
        self.inst_count_lbl = Gtk.Label(label="0 plugins")
        self.inst_count_lbl.get_style_context().add_class("cs-count-pill")
        self.inst_filter_entry = Gtk.Entry()
        self.inst_filter_entry.set_placeholder_text("Filter installed plugins...")
        self.inst_filter_entry.set_width_chars(24)
        self.inst_filter_entry.get_style_context().add_class("cs-entry")
        self.inst_filter_entry.connect("changed", lambda *_: self._render_installed_list())
        inst_hdr.pack_start(inst_t, False, False, 0)
        inst_hdr.pack_start(self.inst_count_lbl, False, False, 0)
        inst_hdr.pack_end(self.inst_filter_entry, False, False, 0)
        inst_page.pack_start(inst_hdr, False, False, 0)

        inst_sc = Gtk.ScrolledWindow()
        inst_sc.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.installed_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        inst_sc.add(self.installed_box)
        inst_page.pack_start(inst_sc, True, True, 0)
        self.ext_stack.add_named(inst_page, "installed")

        outer.pack_start(self.ext_stack, True, True, 0)
        self._current_repo_plugins = []
        self._current_repo_url = ""
        self._current_repo_name = ""
        self._repo_plugins_cache = {}
        return outer

    def _switch_ext_tab(self, tab: str):
        self.ext_stack.set_visible_child_name(tab)
        r_ctx = self.ext_tab_repos_btn.get_style_context()
        i_ctx = self.ext_tab_inst_btn.get_style_context()
        if tab == "repos":
            r_ctx.remove_class("cs-cat-tab")
            r_ctx.add_class("cs-cat-tab-active")
            i_ctx.remove_class("cs-cat-tab-active")
            i_ctx.add_class("cs-cat-tab")
        else:
            i_ctx.remove_class("cs-cat-tab")
            i_ctx.add_class("cs-cat-tab-active")
            r_ctx.remove_class("cs-cat-tab-active")
            r_ctx.add_class("cs-cat-tab")
            self._render_installed_list()

    def _add_repo(self):
        url = self.repo_entry.get_text().strip()
        if not url:
            return
        try:
            raw_ig = self.db.get_setting("ignored_repos", "")
            if raw_ig:
                ig = [u for u in json.loads(raw_ig) if u != url]
                self.db.set_setting("ignored_repos", json.dumps(ig))
        except Exception:
            pass
        self.set_status(f"Fetching repository {url}...")

        def worker():
            try:
                res = self.bridge.call("fetch_repo", {"url": url}, timeout=30)
                repo = res.get("repository") or {}
                resolved = res.get("resolvedUrl") or url
                rname = repo.get("name") or url
                self.db.upsert_repository(
                    url=url,
                    name=rname,
                    description=repo.get("description") or "",
                    icon_url=repo.get("iconUrl") or "",
                    resolved_url=resolved,
                )
                plugins = res.get("plugins") or []
                self._current_repo_url = url
                self._current_repo_name = rname
                self._current_repo_plugins = plugins
                self._repo_plugins_cache[url] = (rname, plugins)
                GLib.idle_add(lambda: (self.repo_entry.set_text(""), self._switch_ext_tab("repos"), self._refresh_installed_plugins_ui(), self._render_repo_plugins()))
                self.set_status(f"Repo loaded: {len(plugins)} plugins")
            except Exception as exc:
                self.set_status(f"Repo error: {exc}")

        threading.Thread(target=worker, daemon=True).start()

    def _open_saved_repo(self, repo_row: dict, force: bool = False):
        rurl = repo_row["url"]
        rname = repo_row["name"] or rurl
        self._current_repo_url = rurl
        self._current_repo_name = rname
        self._refresh_repos_sidebar()

        if not force and rurl in self._repo_plugins_cache:
            self._current_repo_name, self._current_repo_plugins = self._repo_plugins_cache[rurl]
            self._render_repo_plugins()
            self.set_status(f"{rname}: {len(self._current_repo_plugins)} plugins")
            return

        self.ext_repo_title_lbl.set_text(f"Loading {rname}...")
        self.ext_repo_count_lbl.hide()
        self.set_status(f"Loading {rname}...")

        def worker():
            try:
                res = self.bridge.call("fetch_repo", {"url": repo_row.get("resolved_url") or rurl}, timeout=30)
                plugins = res.get("plugins") or []
                self._repo_plugins_cache[rurl] = (rname, plugins)
                if self._current_repo_url == rurl:
                    self._current_repo_plugins = plugins
                    GLib.idle_add(self._render_repo_plugins)
                self.set_status(f"{rname}: {len(plugins)} plugins")
            except Exception as exc:
                err_txt = str(exc)
                if self._current_repo_url == rurl:
                    GLib.idle_add(lambda: self._render_repo_error(repo_row, rname, err_txt))
                self.set_status(f"Repo error: {err_txt}")

        threading.Thread(target=worker, daemon=True).start()

    def _render_repo_error(self, repo_row: dict, rname: str, err_txt: str):
        self.ext_repo_title_lbl.set_text(f"Failed to load {rname}")
        self.ext_repo_count_lbl.hide()
        for ch in self.repo_plugins_box.get_children():
            self.repo_plugins_box.remove(ch)

        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card.get_style_context().add_class("cs-panel")
        t = Gtk.Label(label="Repository Unavailable")
        t.set_xalign(0)
        t.get_style_context().add_class("cs-section-title")
        msg = Gtk.Label(label=f"{err_txt}\n\nThis repository returned an invalid/HTML response or is offline upstream.")
        msg.set_xalign(0)
        msg.set_line_wrap(True)
        msg.get_style_context().add_class("cs-muted")

        actions = Gtk.Box(spacing=8)
        retry_b = Gtk.Button(label="Retry")
        retry_b.get_style_context().add_class("cs-btn-primary")
        retry_b.connect("clicked", lambda *_, r=repo_row: self._open_saved_repo(r, force=True))
        rem_b = Gtk.Button(label="Remove Repository")
        rem_b.get_style_context().add_class("cs-toolbar-btn")
        rem_b.connect("clicked", lambda *_, u=repo_row["url"]: self._delete_saved_repo(u))
        actions.pack_start(retry_b, False, False, 0)
        actions.pack_start(rem_b, False, False, 0)

        card.pack_start(t, False, False, 0)
        card.pack_start(msg, False, False, 0)
        card.pack_start(actions, False, False, 0)
        self.repo_plugins_box.pack_start(card, False, False, 8)
        self.repo_plugins_box.show_all()

    def _refresh_repos_sidebar(self):
        for ch in self.repos_box.get_children():
            self.repos_box.remove(ch)

        repos = self.db.list_repositories()
        self.ext_tab_repos_btn.set_label(f"Repositories ({len(repos)})" if repos else "Repositories")
        if not repos:
            hint = Gtk.Label(label="No repositories yet.\nPaste a repo URL above.")
            hint.set_line_wrap(True)
            hint.set_xalign(0)
            hint.get_style_context().add_class("cs-muted")
            self.repos_box.pack_start(hint, False, False, 6)
            self.repos_box.show_all()
            return

        for repo in repos:
            is_sel = repo["url"] == self._current_repo_url
            row_btn = Gtk.Button()
            row_btn.set_relief(Gtk.ReliefStyle.NONE)
            row_btn.get_style_context().add_class("cs-repo-card-active" if is_sel else "cs-repo-card")

            hbox = Gtk.Box(spacing=6)
            info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            nm = Gtk.Label(label=repo["name"] or "Repository")
            nm.set_xalign(0)
            nm.set_ellipsize(Pango.EllipsizeMode.END)
            nm.get_style_context().add_class("cs-person-name")
            sub_txt = (repo.get("description") or urllib.parse.urlparse(repo.get("resolved_url") or repo["url"]).netloc or repo["url"]).strip()
            sub = Gtk.Label(label=sub_txt)
            sub.set_xalign(0)
            sub.set_ellipsize(Pango.EllipsizeMode.END)
            sub.get_style_context().add_class("cs-ep-date")
            info.pack_start(nm, False, False, 0)
            info.pack_start(sub, False, False, 0)
            hbox.pack_start(info, True, True, 0)

            ref_b = Gtk.Button()
            ref_b.set_relief(Gtk.ReliefStyle.NONE)
            ref_b.add(Gtk.Image.new_from_icon_name("view-refresh-symbolic", Gtk.IconSize.MENU))
            ref_b.set_tooltip_text("Refresh repository")
            ref_b.get_style_context().add_class("cs-history-del")
            ref_b.connect("clicked", lambda *_, r=repo: self._open_saved_repo(r, force=True))

            del_b = Gtk.Button()
            del_b.set_relief(Gtk.ReliefStyle.NONE)
            del_b.add(Gtk.Image.new_from_icon_name("edit-delete-symbolic", Gtk.IconSize.MENU))
            del_b.set_tooltip_text("Remove repository")
            del_b.get_style_context().add_class("cs-history-del")
            del_b.connect("clicked", lambda *_, u=repo["url"]: self._delete_saved_repo(u))

            hbox.pack_end(del_b, False, False, 0)
            hbox.pack_end(ref_b, False, False, 0)
            row_btn.add(hbox)
            row_btn.connect("clicked", lambda *_, r=repo: self._open_saved_repo(r))
            self.repos_box.pack_start(row_btn, False, False, 0)

        self.repos_box.show_all()

    def _delete_saved_repo(self, url: str):
        try:
            row = next((r for r in self.db.list_repositories() if r["url"] == url), None)
            raw_ig = self.db.get_setting("ignored_repos", "")
            ig = set(json.loads(raw_ig)) if raw_ig else set()
            ig.add(url)
            if row and row.get("resolved_url"):
                ig.add(row["resolved_url"])
            self.db.set_setting("ignored_repos", json.dumps(sorted(ig)))
        except Exception:
            pass
        self.db.delete_repository(url)
        self._repo_plugins_cache.pop(url, None)
        if self._current_repo_url == url:
            self._current_repo_url = ""
            self._current_repo_name = ""
            self._current_repo_plugins = []
        self._refresh_installed_plugins_ui()
        self._render_repo_plugins()

    def _render_installed_list(self):
        for ch in self.installed_box.get_children():
            self.installed_box.remove(ch)
        flt = self.inst_filter_entry.get_text().strip().lower() if hasattr(self, "inst_filter_entry") else ""
        all_plgs = self.db.list_plugins()
        self.ext_tab_inst_btn.set_label(f"Installed ({len(all_plgs)})" if all_plgs else "Installed")
        shown = [p for p in all_plgs if not flt or flt in (p["name"] or "").lower() or flt in (p.get("internal_name") or "").lower()]
        self.inst_count_lbl.set_text(f"{len(shown)} plugin" if len(shown) == 1 else f"{len(shown)} plugins")

        if not shown:
            lbl = Gtk.Label(label="No installed plugins match." if all_plgs else "No plugins installed yet.")
            lbl.get_style_context().add_class("cs-muted")
            self.installed_box.pack_start(lbl, False, False, 14)
            self.installed_box.show_all()
            return

        for plg in shown:
            card = Gtk.Box(spacing=10)
            card.get_style_context().add_class("cs-ep-row")

            info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            top = Gtk.Box(spacing=8)
            nm = Gtk.Label(label=plg["name"] or plg["internal_name"])
            nm.set_xalign(0)
            nm.set_ellipsize(Pango.EllipsizeMode.END)
            nm.get_style_context().add_class("cs-person-name")
            ver = Gtk.Label(label=f"v{plg['version']}")
            ver.get_style_context().add_class("cs-count-pill")
            top.pack_start(nm, False, False, 0)
            top.pack_start(ver, False, False, 0)
            info.pack_start(top, False, False, 0)

            src = plg.get("repo_url") or os.path.basename(plg["file_path"])
            sub = Gtk.Label(label=src)
            sub.set_xalign(0)
            sub.set_ellipsize(Pango.EllipsizeMode.END)
            sub.get_style_context().add_class("cs-ep-date")
            info.pack_start(sub, False, False, 0)
            card.pack_start(info, True, True, 0)

            sw = Gtk.Switch()
            sw.set_valign(Gtk.Align.CENTER)
            sw.set_active(bool(plg.get("enabled", 1)))
            sw.set_tooltip_text("Enable / Disable plugin")
            sw.connect("notify::active", lambda w, _ps, p=plg: self._toggle_plugin_enabled(p["file_path"], w.get_active()))
            card.pack_start(sw, False, False, 0)

            rm_b = Gtk.Button()
            rm_b.set_relief(Gtk.ReliefStyle.NONE)
            rm_b.set_valign(Gtk.Align.CENTER)
            rm_b.add(Gtk.Image.new_from_icon_name("user-trash-symbolic", Gtk.IconSize.MENU))
            rm_b.set_tooltip_text("Uninstall plugin")
            rm_b.get_style_context().add_class("cs-history-del")
            rm_b.connect("clicked", lambda *_, fp=plg["file_path"]: self._uninstall_plugin(fp))
            card.pack_end(rm_b, False, False, 0)
            self.installed_box.pack_start(card, False, False, 0)

        self.installed_box.show_all()

    def _toggle_plugin_enabled(self, file_path: str, enabled: bool):
        self.db.set_plugin_enabled(file_path, enabled)

        def worker():
            try:
                method = "load_plugin" if enabled else "unload_plugin"
                self.bridge.call(method, {"filePath": file_path}, timeout=30)
                self._sync_providers()
            except Exception as exc:
                self.set_status(f"Toggle error: {exc}")

        threading.Thread(target=worker, daemon=True).start()

    def _refresh_installed_plugins_ui(self):
        self._refresh_repos_sidebar()
        self._render_installed_list()
        if not self._current_repo_url:
            repos = self.db.list_repositories()
            if repos:
                self._open_saved_repo(repos[0])
            else:
                self._render_repo_plugins()

    def _render_repo_plugins(self):
        for ch in self.repo_plugins_box.get_children():
            self.repo_plugins_box.remove(ch)

        if not self._current_repo_url:
            self.ext_repo_title_lbl.set_text("Select a Repository")
            self.ext_repo_count_lbl.hide()
            lbl = Gtk.Label(label="Pick a saved repository on the left or add one above.")
            lbl.get_style_context().add_class("cs-muted")
            self.repo_plugins_box.pack_start(lbl, False, False, 18)
            self.repo_plugins_box.show_all()
            return

        flt = self.ext_filter_entry.get_text().strip().lower()
        installed_names = {p["internal_name"] for p in self.db.list_plugins()}
        filtered = [p for p in self._current_repo_plugins if not flt or flt in (p.get("name") or p.get("internalName") or "").lower()]

        self.ext_repo_title_lbl.set_text(self._current_repo_name or "Repository")
        self.ext_repo_count_lbl.set_text(f"{len(filtered)} plugins")
        self.ext_repo_count_lbl.set_no_show_all(False)
        self.ext_repo_count_lbl.show()

        if not filtered:
            lbl = Gtk.Label(label="No plugins found." if flt else "No plugins listed in this repository.")
            lbl.get_style_context().add_class("cs-muted")
            self.repo_plugins_box.pack_start(lbl, False, False, 16)
            self.repo_plugins_box.show_all()
            return

        st_map = {
            0: ("Down", "cs-status-down"),
            1: ("OK", "cs-status-ok"),
            2: ("Slow", "cs-status-warn"),
            3: ("Beta", "cs-status-warn"),
        }
        for plg in filtered:
            name = plg.get("name") or plg.get("internalName") or ""
            card = Gtk.Box(spacing=10)
            card.get_style_context().add_class("cs-ep-row")

            info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
            top_row = Gtk.Box(spacing=6)
            title = Gtk.Label(label=name)
            title.set_xalign(0)
            title.set_ellipsize(Pango.EllipsizeMode.END)
            title.get_style_context().add_class("cs-person-name")
            top_row.pack_start(title, False, False, 0)

            lang = (plg.get("language") or "").strip().upper()
            if lang:
                lang_b = Gtk.Label(label=lang)
                lang_b.get_style_context().add_class("cs-prov-lang-badge")
                top_row.pack_start(lang_b, False, False, 0)

            st_txt, st_cls = st_map.get(plg.get("status", 1), ("OK", "cs-status-ok"))
            st_b = Gtk.Label(label=st_txt)
            st_b.get_style_context().add_class(st_cls)
            top_row.pack_start(st_b, False, False, 0)
            info.pack_start(top_row, False, False, 0)

            desc_txt = (plg.get("description") or "").strip() or ", ".join(plg.get("tvTypes") or [])
            if desc_txt:
                desc = Gtk.Label(label=desc_txt)
                desc.set_xalign(0)
                desc.set_ellipsize(Pango.EllipsizeMode.END)
                desc.get_style_context().add_class("cs-muted")
                info.pack_start(desc, False, False, 0)
            card.pack_start(info, True, True, 0)

            plg_url = (plg.get("url") or "").strip()
            is_inst = (plg.get("internalName") or name) in installed_names
            if not plg_url:
                btn = Gtk.Button(label="Unavailable")
                btn.set_sensitive(False)
                btn.set_tooltip_text("No download URL provided by repository")
                btn.get_style_context().add_class("cs-toolbar-btn")
            else:
                base_lbl = "Reinstall" if is_inst else "Install"
                btn = Gtk.Button(label=base_lbl)
                btn.get_style_context().add_class("cs-toolbar-btn" if is_inst else "cs-btn-primary")
                btn.connect(
                    "clicked",
                    lambda b, p=plg, orig=base_lbl: (
                        b.set_sensitive(False),
                        b.set_label("Installing..."),
                        self._install_remote_plugin(p, b, orig),
                    ),
                )
            btn.set_valign(Gtk.Align.CENTER)
            card.pack_end(btn, False, False, 0)
            self.repo_plugins_box.pack_start(card, False, False, 0)
        self.repo_plugins_box.show_all()

    def _install_remote_plugin(self, plg: dict, btn: Gtk.Button = None, orig_label: str = "Install"):
        plg_url = (plg.get("url") or "").strip()
        if not plg_url:
            self.set_status("Install skipped: no download URL.")
            if btn:
                btn.set_sensitive(True)
                btn.set_label(orig_label)
            return
        internal = (plg.get("internalName") or plg.get("name") or "plugin").strip()
        repo_url = self._current_repo_url or "repo"
        self.set_status(f"Installing {internal}...")

        def worker():
            try:
                res = self.bridge.call(
                    "download_and_load_plugin",
                    {"url": plg_url, "internalName": internal, "repoName": repo_url},
                    timeout=90,
                )
                self.db.upsert_plugin(
                    file_path=res["filePath"],
                    internal_name=internal,
                    name=res.get("name") or plg.get("name") or internal,
                    repo_url=self._current_repo_url,
                    plugin_url=plg_url,
                    version=res.get("version") or plg.get("version") or 1,
                    metadata=plg,
                )
                self._sync_providers()
                GLib.idle_add(lambda: (self._refresh_installed_plugins_ui(), self._render_repo_plugins()))
                self.set_status(f"Installed {internal}")
                # Meta-plugins like MegaProvider add repos asynchronously
                for delay in (1.5, 3.0):
                    time.sleep(delay)
                    added = self.bridge.sync_added_repos()
                    if added > 0:
                        GLib.idle_add(self._refresh_installed_plugins_ui)
                        self.set_status(f"Added {added} repo(s) from {internal}")
                        break
            except Exception as exc:
                err_msg = str(exc)
                self.set_status(f"Install failed ({internal}): {err_msg}")
                if btn:
                    def restore():
                        if btn.get_parent() is not None:
                            btn.set_label("Retry")
                            btn.set_tooltip_text(err_msg)
                            btn.set_sensitive(True)
                        return False
                    GLib.idle_add(restore)

        threading.Thread(target=worker, daemon=True).start()

    def _install_local_cs3(self):
        dlg = Gtk.FileChooserDialog(
            title="Select .cs3 Plugin",
            parent=self,
            action=Gtk.FileChooserAction.OPEN,
        )
        dlg.add_buttons(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL, Gtk.STOCK_OPEN, Gtk.ResponseType.OK)
        flt = Gtk.FileFilter()
        flt.set_name("Cloudstream Plugins (*.cs3)")
        flt.add_pattern("*.cs3")
        dlg.add_filter(flt)
        if dlg.run() == Gtk.ResponseType.OK:
            path = dlg.get_filename()
            dlg.destroy()
            self.set_status(f"Loading {os.path.basename(path)}...")

            def worker():
                try:
                    res = self.bridge.call("load_plugin", {"filePath": path}, timeout=45)
                    self.db.upsert_plugin(
                        file_path=res["filePath"],
                        internal_name=res.get("name") or os.path.basename(path),
                        name=res.get("name") or os.path.basename(path),
                        version=res.get("version") or 1,
                    )
                    self._sync_providers()
                    GLib.idle_add(self._refresh_installed_plugins_ui)
                    self.set_status(f"Loaded {res.get('name')}")
                except Exception as exc:
                    self.set_status(f"Load error: {exc}")

            threading.Thread(target=worker, daemon=True).start()
        else:
            dlg.destroy()

    def _uninstall_plugin(self, file_path: str):
        def worker():
            try:
                self.bridge.call("unload_plugin", {"filePath": file_path}, timeout=15)
            except Exception:
                pass
            if os.path.exists(file_path) and file_path.startswith(DATA_DIR):
                try:
                    os.remove(file_path)
                except Exception:
                    pass
            self.db.delete_plugin(file_path)
            self._sync_providers()
            GLib.idle_add(self._refresh_installed_plugins_ui)

        threading.Thread(target=worker, daemon=True).start()

    # ---------------- TRACKERS PAGE ----------------
    def _build_trackers_page(self):
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        outer.set_margin_top(16)
        outer.set_margin_start(20)
        outer.set_margin_end(20)

        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        panel.get_style_context().add_class("cs-panel")
        t = Gtk.Label(label="AniList Tracker Sync")
        t.set_xalign(0)
        t.get_style_context().add_class("cs-section-title")
        panel.pack_start(t, False, False, 0)

        row = Gtk.Box(spacing=8)
        self.al_token_entry = Gtk.Entry()
        self.al_token_entry.set_placeholder_text("Paste AniList OAuth Access Token...")
        self.al_token_entry.set_text(self.db.get_setting("anilist_token", ""))
        self.al_token_entry.set_visibility(False)
        self.al_token_entry.get_style_context().add_class("cs-entry")

        login_btn = Gtk.Button(label="Get Token (Browser)")
        login_btn.get_style_context().add_class("cs-btn-secondary")
        login_btn.connect("clicked", lambda *_: webbrowser.open(f"https://anilist.co/api/v2/oauth/authorize?client_id={ANILIST_CLIENT_ID}&response_type=token"))

        sync_btn = Gtk.Button(label="Save & Sync")
        sync_btn.get_style_context().add_class("cs-btn-primary")
        sync_btn.connect("clicked", lambda *_: self._sync_anilist())

        row.pack_start(self.al_token_entry, True, True, 0)
        row.pack_start(login_btn, False, False, 0)
        row.pack_start(sync_btn, False, False, 0)
        panel.pack_start(row, False, False, 0)

        self.al_status_lbl = Gtk.Label(label="AniList: Not synced")
        self.al_status_lbl.set_xalign(0)
        self.al_status_lbl.get_style_context().add_class("cs-muted")
        panel.pack_start(self.al_status_lbl, False, False, 0)
        outer.pack_start(panel, False, False, 0)

        # AniList search + synced entries
        srow = Gtk.Box(spacing=8)
        self.al_search_entry = Gtk.Entry()
        self.al_search_entry.set_placeholder_text("Search AniList catalog...")
        self.al_search_entry.get_style_context().add_class("cs-entry")
        self.al_search_entry.connect("activate", lambda *_: self._search_anilist_ui())
        sbtn = Gtk.Button(label="Search AniList")
        sbtn.get_style_context().add_class("cs-btn-secondary")
        sbtn.connect("clicked", lambda *_: self._search_anilist_ui())
        srow.pack_start(self.al_search_entry, True, True, 0)
        srow.pack_start(sbtn, False, False, 0)
        outer.pack_start(srow, False, False, 0)

        sc = Gtk.ScrolledWindow()
        self.al_list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        sc.add(self.al_list_box)
        outer.pack_start(sc, True, True, 0)
        return outer

    def _sync_anilist(self):
        tok = self.al_token_entry.get_text().strip()
        self.db.set_setting("anilist_token", tok)
        if not tok:
            self.al_status_lbl.set_text("AniList token cleared.")
            return

        def worker():
            try:
                user = anilist_viewer(tok)
                lists = anilist_user_list(tok, user["id"])

                def render():
                    self.al_status_lbl.set_text(f"Signed in as {user['name']}")
                    for ch in self.al_list_box.get_children():
                        self.al_list_box.remove(ch)
                    for lst in lists:
                        hdr = Gtk.Label(label=f"{lst['name']} ({len(lst.get('entries', []))})")
                        hdr.set_xalign(0)
                        hdr.get_style_context().add_class("cs-section-title")
                        self.al_list_box.pack_start(hdr, False, False, 0)
                        for e in lst.get("entries", [])[:25]:
                            m = e["media"]
                            row = Gtk.Box(spacing=8)
                            row.get_style_context().add_class("cs-ep-row")
                            t = m["title"].get("userPreferred") or m["title"].get("romaji") or ""
                            lbl = Gtk.Label(label=f"{t} — Ep {e['progress']}/{m.get('episodes') or '?'}")
                            lbl.set_xalign(0)
                            sbtn = Gtk.Button(label="Find in Providers")
                            sbtn.get_style_context().add_class("cs-btn-secondary")
                            sbtn.connect("clicked", lambda *_, q=t: (self.search_entry.set_text(q), self.show_page("search"), self._run_search()))
                            row.pack_start(lbl, True, True, 0)
                            row.pack_end(sbtn, False, False, 0)
                            self.al_list_box.pack_start(row, False, False, 0)
                    self.al_list_box.show_all()

                GLib.idle_add(render)
            except Exception as exc:
                GLib.idle_add(lambda: self.al_status_lbl.set_text(f"Sync failed: {exc}"))

        threading.Thread(target=worker, daemon=True).start()

    def _search_anilist_ui(self):
        q = self.al_search_entry.get_text().strip()
        if not q:
            return

        def worker():
            try:
                items = search_anilist(q)

                def render():
                    for ch in self.al_list_box.get_children():
                        self.al_list_box.remove(ch)
                    for m in items:
                        t = m["title"].get("userPreferred") or m["title"].get("romaji") or ""
                        row = Gtk.Box(spacing=8)
                        row.get_style_context().add_class("cs-ep-row")
                        lbl = Gtk.Label(label=f"{t} ({m.get('seasonYear') or '?'}) • {m.get('episodes') or '?'} eps")
                        lbl.set_xalign(0)
                        sbtn = Gtk.Button(label="Find in Providers")
                        sbtn.get_style_context().add_class("cs-btn-primary")
                        sbtn.connect("clicked", lambda *_, qr=t: (self.search_entry.set_text(qr), self.show_page("search"), self._run_search()))
                        row.pack_start(lbl, True, True, 0)
                        row.pack_end(sbtn, False, False, 0)
                        self.al_list_box.pack_start(row, False, False, 0)
                    self.al_list_box.show_all()

                GLib.idle_add(render)
            except Exception as exc:
                GLib.idle_add(lambda: self.al_status_lbl.set_text(f"AniList search failed: {exc}"))

        threading.Thread(target=worker, daemon=True).start()

    # ---------------- SETTINGS PAGE (4-TAB MOBILE PARITY) ----------------
    def _get_backup_dir(self) -> str:
        default_dir = BACKUPS_DIR
        custom = (self.db.get_setting("backup_dir", "") or "").strip()
        target = custom or default_dir
        try:
            os.makedirs(target, exist_ok=True)
            return target
        except Exception:
            os.makedirs(default_dir, exist_ok=True)
            return default_dir

    def _switch_settings_tab(self, tab: str):
        if not hasattr(self, "settings_stack"):
            return
        self.settings_stack.set_visible_child_name(tab)
        for k, b in self._settings_tab_btns.items():
            ctx = b.get_style_context()
            if k == tab:
                ctx.remove_class("cs-cat-tab")
                ctx.add_class("cs-cat-tab-active")
            else:
                ctx.remove_class("cs-cat-tab-active")
                ctx.add_class("cs-cat-tab")

    def _build_settings_page(self):
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        topbar = Gtk.Box(spacing=10)
        topbar.get_style_context().add_class("cs-topbar")
        hdr_left = Gtk.Box(spacing=8)
        hdr_left.pack_start(Gtk.Image.new_from_icon_name("preferences-system-symbolic", Gtk.IconSize.MENU), False, False, 0)
        hdr_title = Gtk.Label(label="Settings")
        hdr_title.get_style_context().add_class("cs-card-title")
        hdr_title.set_margin_top(0)
        hdr_left.pack_start(hdr_title, False, False, 0)
        topbar.pack_start(hdr_left, False, False, 0)

        tab_box = Gtk.Box(spacing=6)
        self._settings_tab_btns = {}
        for tkey, tlbl in (
            ("general", "General"),
            ("layout", "Layout"),
            ("player", "Player"),
            ("backup", "Updates & Backup"),
        ):
            tb = Gtk.Button(label=tlbl)
            tb.set_relief(Gtk.ReliefStyle.NONE)
            tb.get_style_context().add_class("cs-cat-tab-active" if tkey == "general" else "cs-cat-tab")
            tb.connect("clicked", lambda *_, tk=tkey: self._switch_settings_tab(tk))
            tab_box.pack_start(tb, False, False, 0)
            self._settings_tab_btns[tkey] = tb
        topbar.pack_end(tab_box, False, False, 0)
        outer.pack_start(topbar, False, False, 0)

        self.settings_stack = Gtk.Stack()
        self.settings_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.settings_stack.set_transition_duration(120)

        def wrap_tab(build_fn):
            sc = Gtk.ScrolledWindow()
            sc.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            wrap = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
            wrap.set_halign(Gtk.Align.CENTER)
            wrap.set_size_request(760, -1)
            wrap.set_margin_top(18)
            wrap.set_margin_bottom(28)
            wrap.set_margin_start(20)
            wrap.set_margin_end(20)
            build_fn(wrap)
            sc.add(wrap)
            return sc

        def make_card(icon_name: str, title: str):
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            card.get_style_context().add_class("cs-settings-card")
            hdr = Gtk.Box(spacing=8)
            hdr.pack_start(Gtk.Image.new_from_icon_name(icon_name, Gtk.IconSize.MENU), False, False, 0)
            tl = Gtk.Label(label=title)
            tl.set_xalign(0)
            tl.get_style_context().add_class("cs-settings-hdr")
            hdr.pack_start(tl, False, False, 0)
            card.pack_start(hdr, False, False, 2)
            return card

        def add_row(card: Gtk.Box, title: str, desc: str, control: Gtk.Widget, add_sep: bool = True):
            if add_sep:
                sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
                sep.get_style_context().add_class("cs-divider")
                card.pack_start(sep, False, False, 2)
            row = Gtk.Box(spacing=16)
            row.get_style_context().add_class("cs-settings-row")
            text_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            tl = Gtk.Label(label=title)
            tl.set_xalign(0)
            tl.get_style_context().add_class("cs-settings-title")
            dl = Gtk.Label(label=desc)
            dl.set_xalign(0)
            dl.set_line_wrap(True)
            dl.get_style_context().add_class("cs-settings-desc")
            text_col.pack_start(tl, False, False, 0)
            text_col.pack_start(dl, False, False, 0)
            row.pack_start(text_col, True, True, 0)
            control.set_valign(Gtk.Align.CENTER)
            row.pack_end(control, False, False, 0)
            card.pack_start(row, False, False, 0)

        def make_switch(setting_key: str, default_val: str = "0", on_toggle=None) -> Gtk.Switch:
            sw = Gtk.Switch()
            sw.set_active(self.db.get_setting(setting_key, default_val) == "1")

            def toggled(w, _ps):
                v = "1" if w.get_active() else "0"
                self.db.set_setting(setting_key, v)
                if on_toggle:
                    on_toggle(w.get_active())

            sw.connect("notify::active", toggled)
            return sw

        def make_slider(setting_key: str, default_val: int, lo: int, hi: int, suffix: str = "", on_change=None):
            cur = max(lo, min(hi, int(float(self.db.get_setting(setting_key, str(default_val))))))
            box = Gtk.Box(spacing=8)
            adj = Gtk.Adjustment(value=cur, lower=lo, upper=hi, step_increment=1, page_increment=5)
            sc = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=adj)
            sc.set_digits(0)
            sc.set_draw_value(False)
            sc.set_size_request(180, -1)
            val_lbl = Gtk.Label(label=f"{cur}{suffix}")
            val_lbl.get_style_context().add_class("cs-count-pill")

            def changed(w):
                v = int(round(w.get_value()))
                val_lbl.set_text(f"{v}{suffix}")
                self.db.set_setting(setting_key, str(v))
                if on_change:
                    on_change(v)

            sc.connect("value-changed", changed)
            box.pack_start(sc, False, False, 0)
            box.pack_start(val_lbl, False, False, 0)
            return box

        # ================= TAB 1: GENERAL =================
        def build_general(wrap: Gtk.Box):
            lang_card = make_card("preferences-desktop-locale-symbolic", "Language & Content")
            lang_entry = Gtk.Entry()
            lang_entry.set_text(self.db.get_setting("ext_langs", "hi, en"))
            lang_entry.set_width_chars(20)
            lang_entry.get_style_context().add_class("cs-entry")
            lang_entry.connect("changed", lambda e: self.db.set_setting("ext_langs", e.get_text().strip()))
            add_row(lang_card, "Extension Languages", "Preferred language codes shown or prioritized", lang_entry, add_sep=False)

            media_types_all = [
                ("Movie", "Movie"),
                ("TvSeries", "Series"),
                ("Anime", "Anime"),
                ("AnimeMovie", "Anime Movie"),
                ("Cartoon", "Cartoon"),
                ("AsianDrama", "Asian Drama"),
                ("Documentary", "Documentary"),
                ("OVA", "OVA"),
                ("Torrent", "Torrent"),
                ("Live", "Live"),
            ]
            raw_pm = self.db.get_setting("preferred_media_list", "")
            try:
                sel_media = json.loads(raw_pm) if raw_pm else [k for k, _ in media_types_all]
            except Exception:
                sel_media = [k for k, _ in media_types_all]
            sel_set = set(sel_media)

            def media_summary() -> str:
                chosen = [lbl for k, lbl in media_types_all if k in sel_set]
                if not chosen or len(chosen) == len(media_types_all):
                    return "All (" + ", ".join(lbl for _, lbl in media_types_all[:5]) + "...)"
                return ", ".join(chosen)

            media_btn = Gtk.Button()
            media_btn.get_style_context().add_class("cs-provider-pill")
            mb_box = Gtk.Box(spacing=6)
            media_lbl = Gtk.Label(label=media_summary())
            media_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            media_lbl.set_max_width_chars(32)
            mb_box.pack_start(media_lbl, False, False, 0)
            mb_box.pack_start(Gtk.Image.new_from_icon_name("pan-down-symbolic", Gtk.IconSize.MENU), False, False, 0)
            media_btn.add(mb_box)

            def open_media_picker(*_):
                pop = Gtk.Popover.new(media_btn)
                pop.get_style_context().add_class("cs-popover")
                pbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
                pbox.set_margin_top(8)
                pbox.set_margin_bottom(8)
                pbox.set_margin_start(10)
                pbox.set_margin_end(10)
                for mk, mlbl in media_types_all:
                    cb = Gtk.CheckButton(label=mlbl)
                    cb.set_active(mk in sel_set)

                    def on_tog(btn, k=mk):
                        if btn.get_active():
                            sel_set.add(k)
                        else:
                            sel_set.discard(k)
                        self.db.set_setting("preferred_media_list", json.dumps(sorted(sel_set)))
                        media_lbl.set_text(media_summary())

                    cb.connect("toggled", on_tog)
                    pbox.pack_start(cb, False, False, 0)
                pop.add(pbox)
                pop.show_all()
                pop.popup()

            media_btn.connect("clicked", open_media_picker)
            add_row(lang_card, "Preferred Media", "Select media categories shown across Home and Search", media_btn)
            wrap.pack_start(lang_card, False, False, 0)

            dl_card = make_card("folder-download-symbolic", "Downloads")
            dl_ctrl = Gtk.Box(spacing=6)
            dl_path_lbl = Gtk.Label(label=self._get_download_dir())
            dl_path_lbl.set_ellipsize(Pango.EllipsizeMode.START)
            dl_path_lbl.set_max_width_chars(28)
            dl_path_lbl.get_style_context().add_class("cs-path-pill")

            def choose_dl_dir(*_):
                dlg = Gtk.FileChooserDialog(title="Select Download Folder", parent=self, action=Gtk.FileChooserAction.SELECT_FOLDER)
                dlg.add_buttons(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL, "Select", Gtk.ResponseType.OK)
                dlg.set_current_folder(self._get_download_dir())
                if dlg.run() == Gtk.ResponseType.OK:
                    chosen = dlg.get_filename()
                    if chosen:
                        self.db.set_setting("download_dir", chosen)
                        dl_path_lbl.set_text(chosen)
                        self.set_status(f"Download path updated: {chosen}")
                dlg.destroy()

            b_btn = Gtk.Button(label="Browse")
            b_btn.get_style_context().add_class("cs-btn-primary")
            b_btn.connect("clicked", choose_dl_dir)
            o_btn = Gtk.Button(label="Open")
            o_btn.get_style_context().add_class("cs-toolbar-btn")
            o_btn.connect("clicked", lambda *_: subprocess.Popen(["xdg-open", self._get_download_dir()], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
            r_btn = Gtk.Button(label="Reset")
            r_btn.get_style_context().add_class("cs-toolbar-btn")
            r_btn.connect("clicked", lambda *_: (self.db.set_setting("download_dir", ""), dl_path_lbl.set_text(self._get_download_dir())))
            dl_ctrl.pack_start(dl_path_lbl, False, False, 0)
            dl_ctrl.pack_start(b_btn, False, False, 0)
            dl_ctrl.pack_start(o_btn, False, False, 0)
            dl_ctrl.pack_start(r_btn, False, False, 0)
            add_row(dl_card, "Download Path", "Directory where videos and subtitles are stored", dl_ctrl, add_sep=False)
            add_row(dl_card, "Parallel Downloads", "How many items can download simultaneously", make_slider("parallel_downloads", 3, 1, 10))
            add_row(dl_card, "Concurrent Connections", "Segment connections used while downloading", make_slider("concurrent_connections", 4, 1, 10))
            wrap.pack_start(dl_card, False, False, 0)

            net_card = make_card("network-workgroup-symbolic", "ISP Bypasses")
            doh_cb = Gtk.ComboBoxText()
            doh_opts = [("none", "Disabled (System DNS)"), ("cloudflare", "Cloudflare (1.1.1.1)"), ("google", "Google (8.8.8.8)"), ("quad9", "Quad9 (9.9.9.9)"), ("adguard", "AdGuard DoH")]
            cur_doh = self.db.get_setting("doh_provider", "none")
            for i, (dk, dl) in enumerate(doh_opts):
                doh_cb.append_text(dl)
                if dk == cur_doh:
                    doh_cb.set_active(i)

            def push_net():
                threading.Thread(target=self.bridge.apply_network_settings, daemon=True).start()

            doh_cb.connect("changed", lambda cb: (self.db.set_setting("doh_provider", doh_opts[cb.get_active()][0]), push_net()))
            add_row(net_card, "DNS over HTTPS", "Encrypt DNS lookups to bypass ISP domain blocks", doh_cb, add_sep=False)
            add_row(
                net_card,
                "GitHub Proxy (jsDelivr)",
                "Route raw GitHub repo/extension downloads through cdn.jsdelivr.net",
                make_switch("github_proxy", "0", lambda *_: push_net()),
            )
            wrap.pack_start(net_card, False, False, 0)

            lnk_card = make_card("dialog-information-symbolic", "Links & Community")
            links_row = Gtk.Box(spacing=8)
            for l_lbl, l_url in (
                ("GitHub", "https://github.com/recloudstream/cloudstream"),
                ("QuickNovel", "https://github.com/LagradOst/QuickNovel"),
                ("Discord", "https://discord.gg/5Hus6fM"),
                ("Wiki", "https://cloudstream.miraheze.org/"),
            ):
                lb = Gtk.Button(label=l_lbl)
                lb.get_style_context().add_class("cs-toolbar-btn")
                lb.connect("clicked", lambda *_, u=l_url: webbrowser.open(u))
                links_row.pack_start(lb, False, False, 0)
            add_row(lnk_card, "CloudStream Upstream", "Official project links and documentation", links_row, add_sep=False)

            ben_cnt = [int(float(self.db.get_setting("benene_count", "0")))]
            ben_btn = Gtk.Button(label=f"Give a Benene ({ben_cnt[0]})")
            ben_btn.get_style_context().add_class("cs-btn-secondary")

            def inc_ben(_b):
                ben_cnt[0] += 1
                self.db.set_setting("benene_count", str(ben_cnt[0]))
                ben_btn.set_label(f"Give a Benene ({ben_cnt[0]})")

            ben_btn.connect("clicked", inc_ben)
            add_row(lnk_card, "Benenes", "Fun appreciation counter from CloudStream", ben_btn)
            wrap.pack_start(lnk_card, False, False, 0)

        # ================= TAB 2: LAYOUT =================
        def build_layout(wrap: Gtk.Box):
            looks_card = make_card("preferences-desktop-display-symbolic", "Looks")
            theme_cb = Gtk.ComboBoxText()
            themes = [("dark", "Cloudstream Dark"), ("amoled", "AMOLED Black"), ("dracula", "Dracula"), ("silentblue", "Silent Blue")]
            cur_theme = self.db.get_setting("theme", "dark")
            for idx, (k, lbl) in enumerate(themes):
                theme_cb.append_text(lbl)
                if k == cur_theme:
                    theme_cb.set_active(idx)
            theme_cb.connect("changed", lambda cb: (self.db.set_setting("theme", themes[cb.get_active()][0]), self._apply_theme(themes[cb.get_active()][0])))
            add_row(looks_card, "App Theme", "Switch surface palette across sidebar, panels, and cards", theme_cb, add_sep=False)

            acc_cb = Gtk.ComboBoxText()
            accents = [
                ("blue", "CloudStream Indigo"),
                ("cyan", "Ocean Cyan"),
                ("violet", "Royal Violet"),
                ("emerald", "Emerald Teal"),
                ("rose", "Crimson Rose"),
            ]
            cur_acc = self.db.get_setting("accent", "blue")
            for idx, (k, lbl) in enumerate(accents):
                acc_cb.append_text(lbl)
                if k == cur_acc:
                    acc_cb.set_active(idx)
            acc_cb.connect("changed", lambda cb: (self.db.set_setting("accent", accents[cb.get_active()][0]), self._apply_theme(self.db.get_setting("theme", "dark"), accents[cb.get_active()][0])))
            add_row(looks_card, "Primary Color", "Applies across switches, sliders, active buttons, cards, and player", acc_cb)
            wrap.pack_start(looks_card, False, False, 0)

            feat_card = make_card("view-grid-symbolic", "Features")
            add_row(feat_card, "Advanced Search", "Separate search results cleanly by provider", make_switch("advanced_search", "1"), add_sep=False)
            add_row(feat_card, "Search Suggestions & History", "Display recent search query pills", make_switch("search_suggestions_enabled", "1", lambda *_: self._refresh_search_history()))
            add_row(feat_card, "Show Trailers", "Display Trailer button on details pages", make_switch("show_trailers", "1"))
            add_row(feat_card, "Show Cast Panel", "Display Director, Crew & Cast cards on details", make_switch("show_cast_panel", "1"))
            add_row(feat_card, "Show Player Metadata Overlay", "Show media title on player control bar", make_switch("show_player_meta", "1"))
            add_row(feat_card, "Random Button", "Show shuffle button in Home top bar", make_switch("show_random_btn", "0", lambda *_: self._sync_random_btn_visibility()))
            add_row(feat_card, "Show Sidebar Status", "Display minimal loading and connection status in bottom-left sidebar", make_switch("show_sidebar_status", "1", lambda *_: self._apply_status_visibility()))
            add_row(feat_card, "Confirm Before Exiting", "Prompt before closing CloudStream Linux window", make_switch("confirm_exit", "0"))
            wrap.pack_start(feat_card, False, False, 0)

            post_card = make_card("image-x-generic-symbolic", "Poster Cards")
            add_row(post_card, "Poster Size", "Scale poster grid size (-2 compact to +2 large)", make_slider("poster_size", 0, -2, 2), add_sep=False)
            add_row(post_card, "Poster Titles", "Show title and year below poster artwork", make_switch("show_poster_title", "1"))
            add_row(post_card, "Rating & Quality Badges", "Show star rating and quality badges on posters", make_switch("show_poster_badge", "1"))
            wrap.pack_start(post_card, False, False, 0)

        # ================= TAB 3: PLAYER =================
        def build_player(wrap: Gtk.Box):
            pf_card = make_card("media-playback-start-symbolic", "Player Features")

            add_row(pf_card, "External MPV Player", "Open streams in separate standalone MPV window", make_switch("external_mpv", "0"), add_sep=False)

            prio_cb = Gtk.ComboBoxText()
            prios = [("auto", "Highest Quality (Auto)"), ("fast", "Fastest Start (720p First)"), ("hls", "HLS Streams First")]
            cur_pr = self.db.get_setting("source_priority", "auto")
            for i, (pk, pl) in enumerate(prios):
                prio_cb.append_text(pl)
                if pk == cur_pr:
                    prio_cb.set_active(i)
            prio_cb.connect("changed", lambda cb: self.db.set_setting("source_priority", prios[cb.get_active()][0]))
            add_row(pf_card, "Source Priority", "Decide how extracted video sources are sorted", prio_cb)

            res_cb = Gtk.ComboBoxText()
            res_opts = [("0", "Fit"), ("1", "16:9"), ("2", "4:3"), ("3", "16:10"), ("4", "Fill (Zoom)"), ("5", "Original")]
            cur_res = self.db.get_setting("default_resize_idx", "0")
            for i, (rk, rl) in enumerate(res_opts):
                res_cb.append_text(rl)
                if rk == cur_res:
                    res_cb.set_active(i)
            res_cb.connect("changed", lambda cb: self.db.set_setting("default_resize_idx", res_opts[cb.get_active()][0]))
            add_row(pf_card, "Default Aspect Ratio", "Default screen scaling mode when video starts", res_cb)

            sp_cb = Gtk.ComboBoxText()
            speeds = ["0.75", "1.0", "1.25", "1.5", "1.75", "2.0"]
            cur_sp = self.db.get_setting("default_speed", "1.0")
            for idx, sp in enumerate(speeds):
                sp_cb.append_text(f"{sp}x")
                if sp == cur_sp:
                    sp_cb.set_active(idx)
            sp_cb.connect("changed", lambda cb: self.db.set_setting("default_speed", speeds[cb.get_active()]))
            add_row(pf_card, "Default Playback Speed", "Initial speed when starting video playback", sp_cb)

            add_row(pf_card, "Dynamic Range Compressor", "Balance loud action and quiet dialogue audio (dynaudnorm)", make_switch("drc_enabled", "0"))
            add_row(pf_card, "Autoplay Next Episode", "Start the next episode automatically when current one finishes", make_switch("autoplay_next", "1"))
            add_row(pf_card, "Start Videos Paused", "Wait paused after loading so you can pick source/subtitles calmly", make_switch("start_paused", "0"))
            add_row(pf_card, "Skip OP / Intro & Outro", "Show synced skip popup using AniSkip, IntroDB, TheIntroDB, and chapters", make_switch("enable_skip_intro", "1"))
            add_row(pf_card, "Auto-Skip Intro", "Automatically jump past detected episode openings", make_switch("auto_skip_intro", "0"))

            hw_cb = Gtk.ComboBoxText()
            hw_opts = [
                ("auto-safe", "Auto Safe (Hardware GPU)"),
                ("vaapi", "VA-API (Linux GPU)"),
                ("auto-copy", "Auto Copy (Compatible)"),
                ("no", "Software Decoding (CPU)"),
            ]
            cur_hw = self.db.get_setting("hwdec", "auto-safe")
            for idx, (hk, hl) in enumerate(hw_opts):
                hw_cb.append_text(hl)
                if hk == cur_hw:
                    hw_cb.set_active(idx)
            hw_cb.connect("changed", lambda cb: self.db.set_setting("hwdec", hw_opts[cb.get_active()][0]))
            add_row(pf_card, "Video Decoding", "Controls GPU vs CPU video decoding (smoothness & battery, not download speed)", hw_cb)

            add_row(pf_card, "Update Watch Progress", "Save resume position and Continue Watching history", make_switch("update_progress", "1"))
            add_row(pf_card, "Auto-Sync AniList Progress", "Update AniList episode count after watching 80% of an episode", make_switch("auto_sync_anilist", "1"))
            add_row(pf_card, "Player Seek Amount (Seconds)", "Seconds jumped on Left / Right arrow keys", make_slider("skip_seconds", 10, 5, 60, suffix="s"))

            sub_cb = Gtk.ComboBoxText()
            sub_langs = [("en", "English (en)"), ("hi", "Hindi (hi)"), ("ja", "Japanese (ja)"), ("es", "Spanish (es)"), ("fr", "French (fr)"), ("ar", "Arabic (ar)")]
            cur_sub = self.db.get_setting("sub_lang", "en")
            for idx, (sk, sl) in enumerate(sub_langs):
                sub_cb.append_text(sl)
                if sk == cur_sub:
                    sub_cb.set_active(idx)
            sub_cb.connect("changed", lambda cb: self.db.set_setting("sub_lang", sub_langs[cb.get_active()][0]))
            add_row(pf_card, "Subtitles Language", "Preferred language for auto-selecting stream, OpenSubtitles, and download subtitles", sub_cb)

            sub_sc_cb = Gtk.ComboBoxText()
            sub_scales = [("0.85", "Small (0.85x)"), ("1.0", "Normal (1.0x)"), ("1.25", "Large (1.25x)"), ("1.5", "Extra Large (1.5x)")]
            cur_ssc = self.db.get_setting("sub_scale", "1.0")
            for idx, (sk, sl) in enumerate(sub_scales):
                sub_sc_cb.append_text(sl)
                if sk == cur_ssc:
                    sub_sc_cb.set_active(idx)
            sub_sc_cb.connect("changed", lambda cb: self.db.set_setting("sub_scale", sub_scales[cb.get_active()][0]))
            add_row(pf_card, "Subtitle Text Size", "Scale subtitle font size during playback", sub_sc_cb)
            wrap.pack_start(pf_card, False, False, 0)

            keys_card = make_card("input-keyboard-symbolic", "Player Keyboard Shortcuts")
            keys_grid = Gtk.Grid()
            keys_grid.set_column_spacing(10)
            keys_grid.set_row_spacing(8)
            keys_grid.set_column_homogeneous(True)
            shortcuts = [
                ("Space", "Play / Pause"),
                ("Left / Right", "Seek Back / Forward"),
                ("Up / Down", "Volume Up / Down"),
                ("M", "Mute / Unmute"),
                ("F / Dbl-Click", "Toggle Fullscreen"),
                ("S", "Skip Intro / Outro"),
                ("N / P", "Next / Prev Episode"),
                ("A", "Cycle Audio Track"),
                ("C", "Toggle Subtitles"),
                ("[ / ]", "Speed Slower / Faster"),
                ("L", "Lock Controls"),
                ("Esc", "Exit Fullscreen / Player"),
            ]
            for i, (k_txt, desc_txt) in enumerate(shortcuts):
                tile = Gtk.Box(spacing=8)
                tile.get_style_context().add_class("cs-shortcut-tile")
                dl = Gtk.Label(label=desc_txt)
                dl.set_xalign(0)
                dl.get_style_context().add_class("cs-setting-title")
                kl = Gtk.Label(label=k_txt)
                kl.get_style_context().add_class("cs-keycap")
                tile.pack_start(dl, True, True, 0)
                tile.pack_end(kl, False, False, 0)
                keys_grid.attach(tile, i % 2, i // 2, 1, 1)
            keys_card.pack_start(keys_grid, False, False, 4)
            wrap.pack_start(keys_card, False, False, 0)

            cache_card = make_card("drive-harddisk-symbolic", "Cache & Buffers")
            buf_cb = Gtk.ComboBoxText()
            buf_opts = [("low", "Low RAM (8 MB / 6s)"), ("auto", "Auto (24 MB / 14s)"), ("high", "High Buffer (64 MB / 30s)")]
            cur_buf = self.db.get_setting("buffer_mode", "auto")
            for i, (bk, bl) in enumerate(buf_opts):
                buf_cb.append_text(bl)
                if bk == cur_buf:
                    buf_cb.set_active(i)
            buf_cb.connect("changed", lambda cb: self.db.set_setting("buffer_mode", buf_opts[cb.get_active()][0]))
            add_row(cache_card, "Video Buffer Size", "Memory buffer used by MPV ahead of playback", buf_cb, add_sep=False)

            def cache_mb_text() -> str:
                total_b = 0
                for folder in (POSTER_DIR, os.path.join(DATA_DIR, "http_cache"), os.path.join(DATA_DIR, "subtitles")):
                    if os.path.isdir(folder):
                        for fn in os.listdir(folder):
                            fp = os.path.join(folder, fn)
                            if os.path.isfile(fp):
                                total_b += os.path.getsize(fp)
                return f"{total_b / (1024 * 1024):.1f} MB"

            clr_ctrl = Gtk.Box(spacing=8)
            clr_stat = Gtk.Label(label="Calculating...")
            clr_stat.get_style_context().add_class("cs-muted")
            threading.Thread(target=lambda: GLib.idle_add(lambda t=cache_mb_text(): clr_stat.set_text(t) and False), daemon=True).start()
            clr_btn = Gtk.Button(label="Clear Cache")
            clr_btn.get_style_context().add_class("cs-btn-secondary")

            def clear_all_cache(*_):
                for folder in (POSTER_DIR, os.path.join(DATA_DIR, "http_cache"), os.path.join(DATA_DIR, "subtitles")):
                    if os.path.isdir(folder):
                        for fn in os.listdir(folder):
                            try:
                                os.remove(os.path.join(folder, fn))
                            except Exception:
                                pass
                clr_stat.set_text(cache_mb_text())
                self.set_status("Cleared poster, HTTP, and subtitle cache.")

            clr_btn.connect("clicked", clear_all_cache)
            clr_ctrl.pack_start(clr_stat, False, False, 0)
            clr_ctrl.pack_start(clr_btn, False, False, 0)
            add_row(cache_card, "Clear Image & Stream Cache", "Remove cached posters, HTTP responses, and subtitles", clr_ctrl)
            wrap.pack_start(cache_card, False, False, 0)

        # ================= TAB 4: UPDATES & BACKUP =================
        def build_backup(wrap: Gtk.Box):
            bk_card = make_card("document-save-symbolic", "Backup & Restore")

            bk_btn = Gtk.Button(label="Back up data")
            bk_btn.get_style_context().add_class("cs-btn-primary")
            bk_btn.connect("clicked", lambda *_: self._backup_data_dialog())
            add_row(bk_card, "Back Up Data", "Export repositories, library, watch history, and settings to JSON", bk_btn, add_sep=False)

            bk_loc_ctrl = Gtk.Box(spacing=6)
            bk_loc_lbl = Gtk.Label(label=self._get_backup_dir())
            bk_loc_lbl.set_ellipsize(Pango.EllipsizeMode.START)
            bk_loc_lbl.set_max_width_chars(28)
            bk_loc_lbl.get_style_context().add_class("cs-path-pill")

            def pick_bk_dir(*_):
                dlg = Gtk.FileChooserDialog(title="Select Backup Folder", parent=self, action=Gtk.FileChooserAction.SELECT_FOLDER)
                dlg.add_buttons(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL, "Select", Gtk.ResponseType.OK)
                dlg.set_current_folder(self._get_backup_dir())
                if dlg.run() == Gtk.ResponseType.OK and dlg.get_filename():
                    self.db.set_setting("backup_dir", dlg.get_filename())
                    bk_loc_lbl.set_text(dlg.get_filename())
                dlg.destroy()

            bk_br_btn = Gtk.Button(label="Browse")
            bk_br_btn.get_style_context().add_class("cs-toolbar-btn")
            bk_br_btn.connect("clicked", pick_bk_dir)
            bk_loc_ctrl.pack_start(bk_loc_lbl, False, False, 0)
            bk_loc_ctrl.pack_start(bk_br_btn, False, False, 0)
            add_row(bk_card, "Backup Folder Location", "Default directory for CloudStream JSON backups", bk_loc_ctrl)

            rs_btn = Gtk.Button(label="Restore")
            rs_btn.get_style_context().add_class("cs-btn-secondary")
            rs_btn.connect("clicked", lambda *_: self._restore_data_dialog())
            add_row(bk_card, "Restore Data from Backup", "Import saved repos, library, history, and settings", rs_btn)
            wrap.pack_start(bk_card, False, False, 0)

            ext_card = make_card("application-x-addon-symbolic", "Extensions & Diagnostics")
            add_row(ext_card, "Automatic Plugin Updates", "Check installed plugins against saved repositories", make_switch("auto_plugin_updates", "1"), add_sep=False)

            upd_btn = Gtk.Button(label="Update Plugins")
            upd_btn.get_style_context().add_class("cs-btn-primary")
            upd_btn.connect("clicked", lambda b: self._update_all_plugins(b))
            add_row(ext_card, "Check & Update Installed Plugins", "Re-download any installed plugin whose repository has a newer version", upd_btn)

            tst_btn = Gtk.Button(label="Test Extensions")
            tst_btn.get_style_context().add_class("cs-toolbar-btn")
            tst_btn.connect("clicked", lambda *_: self._test_all_extensions_dialog())
            add_row(ext_card, "Test All Extensions", "Ping active providers and inspect health status", tst_btn)

            log_btn = Gtk.Button(label="Show Log")
            log_btn.get_style_context().add_class("cs-toolbar-btn")
            log_btn.connect("clicked", lambda *_: self._show_bridge_log_dialog())
            add_row(ext_card, "Bridge Log Viewer", "View live CS3 bridge logs and plugin stacktraces", log_btn)
            wrap.pack_start(ext_card, False, False, 0)

            info_card = make_card("dialog-information-symbolic", "Application Info")
            upd_app_ctrl = Gtk.Box(spacing=8)
            upd_app_status = Gtk.Label(label=f"v{APP_VERSION}")
            upd_app_status.get_style_context().add_class("cs-count-pill")
            upd_app_open = Gtk.Button(label="Download")
            upd_app_open.get_style_context().add_class("cs-btn-primary")
            upd_app_open.set_no_show_all(True)
            upd_app_open.hide()
            upd_app_url = [f"https://github.com/{GITHUB_REPO_SLUG}/releases/latest"]
            upd_app_open.connect("clicked", lambda *_: webbrowser.open(upd_app_url[0]))
            upd_app_btn = Gtk.Button(label="Check Updates")
            upd_app_btn.get_style_context().add_class("cs-toolbar-btn")
            upd_app_btn.connect("clicked", lambda b: self._check_app_updates(b, upd_app_status, upd_app_open, upd_app_url))
            upd_app_ctrl.pack_start(upd_app_status, False, False, 0)
            upd_app_ctrl.pack_start(upd_app_open, False, False, 0)
            upd_app_ctrl.pack_start(upd_app_btn, False, False, 0)
            add_row(info_card, "CloudStream Linux Version", f"Check GitHub Releases for newer packages (current v{APP_VERSION})", upd_app_ctrl, add_sep=False)

            gh_ctrl = Gtk.Box(spacing=6)
            wiki_btn = Gtk.Button(label="Wiki")
            wiki_btn.get_style_context().add_class("cs-toolbar-btn")
            wiki_btn.connect("clicked", lambda *_: webbrowser.open(f"https://github.com/{GITHUB_REPO_SLUG}/wiki"))
            issue_btn = Gtk.Button(label="Report Bug / Request")
            issue_btn.get_style_context().add_class("cs-toolbar-btn")
            issue_btn.connect("clicked", lambda *_: webbrowser.open(f"https://github.com/{GITHUB_REPO_SLUG}/issues/new/choose"))
            gh_ctrl.pack_start(wiki_btn, False, False, 0)
            gh_ctrl.pack_start(issue_btn, False, False, 0)
            add_row(info_card, "Documentation & Issues", "Open guides or submit a Linux client bug report / feature request", gh_ctrl)

            app_path_lbl = Gtk.Label(label=BASE_DIR)
            app_path_lbl.get_style_context().add_class("cs-path-pill")
            app_path_lbl.set_ellipsize(Pango.EllipsizeMode.START)
            app_path_lbl.set_max_width_chars(38)
            add_row(info_card, "App Install Directory", "Install directory holding UI, bridge, and tools", app_path_lbl)
            plg_cnt_lbl = Gtk.Label(label=f"{len(self.db.list_plugins())} plugin(s) • {len(self.db.list_repositories())} repo(s)")
            plg_cnt_lbl.get_style_context().add_class("cs-count-pill")
            add_row(info_card, "Extensions Status", "Installed .cs3 plugins and saved repositories", plg_cnt_lbl)
            wrap.pack_start(info_card, False, False, 0)

        self.settings_stack.add_named(wrap_tab(build_general), "general")
        self.settings_stack.add_named(wrap_tab(build_layout), "layout")
        self.settings_stack.add_named(wrap_tab(build_player), "player")
        self.settings_stack.add_named(wrap_tab(build_backup), "backup")
        self._switch_settings_tab("general")

        outer.pack_start(self.settings_stack, True, True, 0)
        return outer

    def _backup_data_dialog(self):
        dlg = Gtk.FileChooserDialog(title="Save CloudStream Backup", parent=self, action=Gtk.FileChooserAction.SAVE)
        dlg.add_buttons(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL, "Save Backup", Gtk.ResponseType.OK)
        dlg.set_current_folder(self._get_backup_dir())
        dlg.set_current_name(f"cloudstream_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json")
        if dlg.run() == Gtk.ResponseType.OK and dlg.get_filename():
            path = dlg.get_filename()
            try:
                payload = self.db.export_backup_dict()
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(payload, f, indent=2)
                self.set_status(f"Backup saved: {os.path.basename(path)}")
            except Exception as exc:
                self.set_status(f"Backup failed: {exc}")
        dlg.destroy()

    def _restore_data_dialog(self):
        dlg = Gtk.FileChooserDialog(title="Restore CloudStream Backup", parent=self, action=Gtk.FileChooserAction.OPEN)
        dlg.add_buttons(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL, "Restore", Gtk.ResponseType.OK)
        dlg.set_current_folder(self._get_backup_dir())
        flt = Gtk.FileFilter()
        flt.set_name("Backup JSON (*.json)")
        flt.add_pattern("*.json")
        dlg.add_filter(flt)
        if dlg.run() == Gtk.ResponseType.OK and dlg.get_filename():
            path = dlg.get_filename()
            try:
                with open(path, "r", encoding="utf-8") as f:
                    payload = json.load(f)
                counts = self.db.import_backup_dict(payload)
                self._apply_theme(self.db.get_setting("theme", "dark"), self.db.get_setting("accent", "blue"))
                self._refresh_repos_sidebar()
                self._refresh_continue_watching_home()
                self._sync_random_btn_visibility()
                self.set_status(f"Restored {counts['repositories']} repo(s), {counts['library_items']} library, {counts['watch_history']} history.")
            except Exception as exc:
                self.set_status(f"Restore failed: {exc}")
        dlg.destroy()

    def _update_all_plugins(self, btn: Gtk.Button):
        btn.set_sensitive(False)
        btn.set_label("Checking...")
        self.set_status("Checking repositories for plugin updates...")

        def worker():
            updated = 0
            skipped_repos = 0
            try:
                installed = self.db.list_plugins()
                needed_urls = {p.get("repo_url") for p in installed if p.get("repo_url")}
                repos = [r for r in self.db.list_repositories() if not needed_urls or r["url"] in needed_urls]
                remote_by_name = {}
                for r in repos:
                    try:
                        res = self.bridge.call("fetch_repo", {"url": r.get("resolved_url") or r["url"]}, timeout=25)
                        for p in (res.get("plugins") or []):
                            iname = (p.get("internalName") or p.get("name") or "").strip()
                            if iname:
                                remote_by_name[iname] = (p, r["url"])
                    except Exception:
                        skipped_repos += 1
                for plg in installed:
                    iname = plg.get("internal_name") or plg.get("name")
                    cand = remote_by_name.get(iname)
                    if not cand:
                        continue
                    r_plg, r_url = cand
                    new_ver = int(r_plg.get("version") or 1)
                    if new_ver > int(plg.get("version") or 1) and r_plg.get("url"):
                        try:
                            res = self.bridge.call("download_and_load_plugin", {"url": r_plg["url"], "internalName": iname, "repoName": r_url}, timeout=90)
                            self.db.upsert_plugin(res["filePath"], iname, res.get("name") or iname, r_url, r_plg["url"], res.get("version") or new_ver, r_plg)
                            updated += 1
                        except Exception:
                            pass
                if updated > 0:
                    self._sync_providers()
                msg = f"Plugin update check done: {updated} updated"
                if skipped_repos:
                    msg += f" ({skipped_repos} offline/HTML repo skipped)"
                self.set_status(msg + ".")
            except Exception as exc:
                self.set_status(f"Update check failed: {exc}")
            finally:
                GLib.idle_add(lambda: (btn.set_sensitive(True), btn.set_label("Update Plugins"), self._refresh_installed_plugins_ui()) and False)

        threading.Thread(target=worker, daemon=True).start()

    def _test_all_extensions_dialog(self):
        dlg = Gtk.Dialog(title="Test All Extensions", transient_for=self, flags=0)
        dlg.add_button("Close", Gtk.ResponseType.CLOSE)
        dlg.set_default_size(560, 440)
        area = dlg.get_content_area()
        area.set_spacing(8)
        area.set_margin_top(12)
        area.set_margin_bottom(10)
        area.set_margin_start(14)
        area.set_margin_end(14)

        status_lbl = Gtk.Label(label=f"Testing {len(self.providers)} active provider(s)...")
        status_lbl.set_xalign(0)
        status_lbl.get_style_context().add_class("cs-muted")
        area.pack_start(status_lbl, False, False, 0)

        sc = Gtk.ScrolledWindow()
        sc.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        res_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        sc.add(res_box)
        area.pack_start(sc, True, True, 0)
        dlg.show_all()

        closed = [False]
        dlg.connect("response", lambda *_: (closed.__setitem__(0, True), dlg.destroy()))

        def worker():
            ok_cnt = 0
            for p in list(self.providers):
                if closed[0]:
                    return
                pname = p["name"]
                mp = (p.get("mainPage") or [{}])[0]
                t0 = time.time()
                try:
                    r = self.bridge.call("get_main_page", {"provider": pname, "page": 1, "name": mp.get("name", ""), "data": mp.get("data", ""), "horizontal": False}, timeout=15)
                    items = sum(len(s.get("list") or []) for s in (r.get("items") or []))
                    dt = int((time.time() - t0) * 1000)
                    msg = f"OK ({items} items, {dt} ms)"
                    cls = "cs-status-ok"
                    ok_cnt += 1
                except Exception as exc:
                    msg = str(exc)[:60]
                    cls = "cs-status-down"

                def add_r(nm=pname, m=msg, c=cls):
                    if closed[0]:
                        return False
                    row = Gtk.Box(spacing=8)
                    row.get_style_context().add_class("cs-ep-row")
                    nl = Gtk.Label(label=nm)
                    nl.set_xalign(0)
                    sl = Gtk.Label(label=m)
                    sl.get_style_context().add_class(c)
                    row.pack_start(nl, True, True, 0)
                    row.pack_end(sl, False, False, 0)
                    res_box.pack_start(row, False, False, 0)
                    res_box.show_all()
                    return False

                GLib.idle_add(add_r)
            GLib.idle_add(lambda: (not closed[0]) and status_lbl.set_text(f"Completed: {ok_cnt}/{len(self.providers)} providers working.") and False)

        threading.Thread(target=worker, daemon=True).start()

    def _check_app_updates(self, btn: Gtk.Button, status_lbl: Gtk.Label, open_btn: Gtk.Button, url_ref: list):
        btn.set_sensitive(False)
        status_lbl.set_text("Checking...")
        open_btn.hide()

        def worker():
            try:
                r = requests.get(
                    f"https://api.github.com/repos/{GITHUB_REPO_SLUG}/releases/latest",
                    headers={"Accept": "application/vnd.github+json", "User-Agent": f"CloudStream-Linux/{APP_VERSION}"},
                    timeout=10,
                )
                r.raise_for_status()
                data = r.json()
                tag = (data.get("tag_name") or "").strip()
                html_url = data.get("html_url") or f"https://github.com/{GITHUB_REPO_SLUG}/releases/latest"
                has_newer = bool(tag) and _parse_semver(tag) > _parse_semver(APP_VERSION)

                def finish():
                    if has_newer:
                        url_ref[0] = html_url
                        status_lbl.set_text(f"New: {tag}")
                        open_btn.show()
                        self.set_status(f"CloudStream Linux {tag} available on GitHub.")
                    else:
                        status_lbl.set_text(f"Up to date (v{APP_VERSION})")
                        self.set_status(f"CloudStream Linux v{APP_VERSION} is up to date.")
                    btn.set_sensitive(True)
                    return False

                GLib.idle_add(finish)
            except Exception as exc:
                msg = f"Check failed"
                err_txt = str(exc)

                def on_err():
                    status_lbl.set_text(msg)
                    btn.set_sensitive(True)
                    self.set_status(f"App update check failed: {err_txt}")
                    return False

                GLib.idle_add(on_err)

        threading.Thread(target=worker, daemon=True).start()

    def _show_bridge_log_dialog(self):
        dlg = Gtk.Dialog(title="CS3 Bridge Logs", transient_for=self, flags=0)
        copy_btn = dlg.add_button("Copy Logs", Gtk.ResponseType.APPLY)
        dlg.add_button("Close", Gtk.ResponseType.CLOSE)
        dlg.set_default_size(680, 460)
        area = dlg.get_content_area()
        area.set_margin_top(10)
        area.set_margin_bottom(10)
        area.set_margin_start(12)
        area.set_margin_end(12)
        sc = Gtk.ScrolledWindow()
        tv = Gtk.TextView()
        tv.set_editable(False)
        tv.set_monospace(True)
        logs = "\n".join(self.bridge.recent_logs) or "No bridge logs captured yet."
        tv.get_buffer().set_text(logs)
        sc.add(tv)
        area.pack_start(sc, True, True, 0)

        def on_resp(_d, resp_id):
            if resp_id == Gtk.ResponseType.APPLY:
                cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
                cb.set_text(logs, -1)
                cb.store()
                copy_btn.set_label("Copied!")
                self.set_status("Copied CS3 bridge logs to clipboard.")
                return
            dlg.destroy()

        dlg.connect("response", on_resp)
        dlg.show_all()

    def _on_delete_event(self, *_):
        if self.db.get_setting("confirm_exit", "0") == "1":
            dlg = Gtk.MessageDialog(
                transient_for=self,
                flags=0,
                message_type=Gtk.MessageType.QUESTION,
                buttons=Gtk.ButtonsType.YES_NO,
                text="Exit CloudStream Linux?",
            )
            dlg.format_secondary_text("Any active video playback will stop.")
            resp = dlg.run()
            dlg.destroy()
            if resp != Gtk.ResponseType.YES:
                return True
        return False

    def _on_destroy(self, *_):
        self.player_box.stop_playback()
        self.bridge.stop()
        Gtk.main_quit()


if __name__ == "__main__":
    win = CloudStreamWindow()
    win.show_all()
    Gtk.main()
