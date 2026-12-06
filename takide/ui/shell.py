"""TakIDE Flet UI shell.

Layout (VSCode-like, touch-first):
┌──────────────────────────────────────────────────────┐
│ activity bar (bottom on phones, side ≥ 900px)        │
├───────┬──────────────────────────────┬───────────────┤
│ side- │ editor tabs (Monaco page via  │ (panel below) │
│ bar   │ in-app webview; native fallback)             │
├───────┴──────────────────────────────┴───────────────┤
│ bottom panel: terminal / output / run                 │
│ status bar                                             │
└──────────────────────────────────────────────────────┘

The Monaco surface opens full-screen via UrlLauncher(IN_APP_WEB_VIEW) —
the editor page (served by our loopback HTTP server) is self-contained with
its own tab strip and symbol keyboard bar, so it behaves like a real editor
view on Android. The Flet side keeps the project tree, git panel, extension
market, runtimes manager, remote SSH panel, terminal and output.
"""
from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from typing import Optional

import flet as ft

from ..core.events import (
    EV_DOC_MODIFIED, EV_DOC_SAVED, EV_EXT_INSTALLED, EV_GIT_STATE,
    EV_LOG_LINE, EV_RUN_FINISHED, EV_RUNTIME_INSTALLING, EV_RUNTIME_READY,
    EV_STATUS, EV_TERMUX_STATE, bus,
)
from ..core.i18n import tr
from ..core.platform import default_workspace_root, human_size, is_android
from ..integrations.git import GitRepo
from ..integrations.termux import TermuxBridge
from ..workspace.languages import lang_info
from ..app_context import AppContext

SIDEBAR_WIDE = 260

# ---------------------------------------------------------------- theme tokens
# Runtime theme palette. T(token) resolves per current theme_mode, so the
# whole shell re-skins on theme change instead of only flet's own chrome
# (the old code hardcoded dark hexes everywhere -> 'light theme not light
# at all places'). Accent colors (focus blue, success green, git badges,
# language colors) are mode-invariant.
_THEME_DARK = {
    "bg_side": "#252526", "bg_editor": "#1e1e1e", "bg_bar": "#1b1b1b",
    "bg_appbar": "#1f1f1f", "bg_tab": "#2d2d2d", "bg_divider": "#333333",
    "text_bright": "#e8e8e8", "text_main": "#cccccc",
    "text_dim": "#b6b6b6", "text_meta": "#9e9e9e", "text_icon": "#d4d4d4",
}
_THEME_LIGHT = {
    # VS Code light chrome values; text kept >=4.5:1 on all light
    # surfaces (verified: #333333 on #f8f8f8 = 12.6:1, #6f6f6f = 5.0:1)
    "bg_side": "#f3f3f3", "bg_editor": "#ffffff", "bg_bar": "#f8f8f8",
    "bg_appbar": "#f5f5f5", "bg_tab": "#ececec", "bg_divider": "#cfcfcf",
    "text_bright": "#1f1f1f", "text_main": "#333333",
    "text_dim": "#6f6f6f", "text_meta": "#6f6f6f", "text_icon": "#4d4d4d",
}
_theme_mode = "dark"


def T(token: str) -> str:
    """Resolve a theme token for the CURRENT theme mode."""
    pal = _THEME_LIGHT if _theme_mode == "light" else _THEME_DARK
    return pal.get(token, _THEME_DARK.get(token, "#cccccc"))


def set_theme_mode(mode: str) -> None:
    """Switch the token palette (used by settings save before rebuild)."""
    global _theme_mode
    _theme_mode = "light" if mode == "light" else "dark"


class TakUI:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx
        self.L = lambda key, **fmt: tr(key, self.ctx.lang(), **fmt)
        self.side_view = "explorer"
        self.bottom_view = "terminal"
        self.bottom_open = True
        self._open_tabs: list[str] = []
        self._active_tab: str = ""
        self._terminal_lines: list[str] = []

    # ================================================================= main
    def build(self) -> ft.Control:
        self.status_text = ft.Text("", size=13, color="#8bb8ff",
                                   no_wrap=False, expand=True)
        self.termux_badge = ft.Text("", size=12, color=T("text_dim"))
        self.branch_badge = ft.Text("∅", size=12, color=T("text_dim"))
        self.side = self._build_sidebar()
        self.editor_area = self._build_editor_area()
        self.body = ft.Row(expand=True, spacing=0,
                           controls=[self.side, self.editor_area])
        self.bottom = self._build_bottom_panel()
        # MD3: on phones (<600dp) the activity views switch via a BOTTOM
        # NavigationBar (thumb-reachable, 80dp, 3-5 destinations); on wide
        # screens we keep the left rail. The old left rail stole 52dp of
        # width on phones forever. NN/g: trim chrome to the essential —
        # workspace/branch/termux/settings moved into the AppBar, so the
        # statusbar now carries only status text.
        if self._phone():
            self.activity_bar = self._build_bottom_nav()
            self.appbar = self._build_appbar()
            self.body.controls = [self.editor_area]
            self.side.visible = False
            # phones: the terminal panel starts CLOSED so the editor keeps
            # its height (it eats 240px — a third of the screen); it opens
            # from the appbar terminal icon and shows output on demand.
            self.bottom.visible = False
            main = ft.Column(
                [self.appbar, self.body, self.bottom], spacing=0, expand=True)
            return ft.Column([main, self.activity_bar], spacing=0, expand=True)
        self.activity_bar = self._build_activity_bar()
        self.appbar = self._build_appbar()
        self.body.controls = [self.activity_bar, self.side, self.editor_area]
        return ft.Column(
            [self.appbar, self.body, self.bottom, self.statusbar()],
            spacing=0, expand=True)

    def statusbar(self) -> ft.Control:
        # save chip: shows current file + dirty state; tap = save.
        # (research: status indicators must show what's happening —
        # unsaved state is the #1 thing editor users glance for)
        self.save_chip = ft.TextButton(
            content=ft.Row([
                ft.Icon(ft.Icons.SAVE_OUTLINED, size=14,
                        color="#d7ba7d" if self._any_dirty() else "#7bc74d"),
                ft.Text(self._chip_label(), size=11, color=T("text_main")),
            ], spacing=6, tight=True),
            style=ft.ButtonStyle(padding=ft.Padding(10, 0, 10, 0)),
            on_click=lambda e: self._palette_save_all(),
        )
        self.statusbar_control = ft.Container(
            content=ft.Row([
                self.branch_badge,
                ft.Container(width=8),
                self.status_text,
                ft.Container(expand=True),
                self.save_chip,
                self.termux_badge,
            ], spacing=4, tight=True),
            bgcolor="#007acc22", padding=ft.Padding(8, 0, 8, 0), height=30,
        )
        return self.statusbar_control

    def _any_dirty(self) -> bool:
        docs = self.ctx.docs
        return bool(docs and any(d.dirty for d in docs.docs.values()))

    def _chip_label(self) -> str:
        if not self._active_tab:
            return self.L("open_editor_full")[:18]
        name = self._active_tab.rsplit("/", 1)[-1]
        return (name[:14] + "…") if len(name) > 14 else name

    def _refresh_save_chip(self) -> None:
        """Dirty/saved flip updates the chip (wired to doc events)."""
        chip = getattr(self, "save_chip", None)
        if chip is None:
            return
        try:
            icon = chip.content.controls[0]
            icon.color = ("#d7ba7d" if self._any_dirty() else "#7bc74d")
            chip.content.controls[1].value = self._chip_label()
            chip.update()
        except Exception:
            pass

    def _build_appbar(self) -> ft.Control:
        """Top app bar: workspace name + primary actions (NN/g: primary
        actions near 2cm; one clear place instead of scattered buttons)."""
        title = Path(self.ctx.workspace_root or "").name or "TakIDE"
        self.ws_title = ft.Text(title, size=16, weight=ft.FontWeight.BOLD,
                                color=T("text_bright"))
        def ap(icon, tip, on_click, icon_size=20):
            return ft.IconButton(icon=icon, icon_size=icon_size,
                                 tooltip=tip, on_click=on_click,
                                 width=48, height=48,
                                 icon_color=T("text_icon"),
                                 style=ft.ButtonStyle(padding=0))
        # terminal toggle: opens/closes the bottom panel from the appbar so
        # the panel never permanently steals editor height on phones
        self.term_toggle_btn = ap(ft.Icons.TERMINAL, self.L("terminal"),
                                  self.toggle_terminal_panel)
        # command palette (research: palettes surface scattered actions;
        # a visible ⌘ hint beats hidden shortcuts on touch)
        self.palette_btn = ap(ft.Icons.MANAGE_SEARCH, "Commands (Ctrl+K)",
                              self.open_palette)
        return ft.Container(
            content=ft.Row([
                ap(ft.Icons.FOLDER_OPEN, self.L("open_workspace"),
                   self.pick_workspace),
                self.ws_title,
                ft.Container(expand=True),
                self.palette_btn,
                self.term_toggle_btn,
                # Run carries a visible LABEL on phones: NN/g research says
                # icon+label beats icon-only for primary actions; tooltips
                # are invisible on touch. Compact screens keep icon-only
                # to fit the row.
                ft.FilledButton(
                    content=ft.Row([
                        ft.Icon(ft.Icons.PLAY_ARROW, size=18),
                        ft.Text(self.L("run_file"), size=13),
                    ], spacing=4, tight=True) if self._phone()
                    else ft.Row([ft.Icon(ft.Icons.PLAY_ARROW, size=18)],
                                tight=True),
                    on_click=lambda e: self.run_active(),
                    style=ft.ButtonStyle(
                        padding=ft.Padding(10, 0, 10, 0),
                        bgcolor="#094771"),
                ),
                ap(ft.Icons.SETTINGS, self.L("settings"),
                   lambda e: self.open_settings()),
            ], spacing=4, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            bgcolor=T("bg_appbar"), padding=ft.Padding(4, 0, 4, 0), height=56,
        )

    # ================================================================ pieces
    def _build_sidebar(self) -> ft.Control:
        self.side_content = ft.ListView(expand=True, spacing=0, padding=4)
        self.side_header = ft.Text(self.L("activity_explorer"),
                                  size=11, color=T("text_dim"))
        # medium window class (600-840dp): 200px sidebar keeps the editor
        # usable on small tablets; expanded class gets the full 260px
        self.side_panel = ft.Container(
            width=None if self._phone() else (
                200 if self._medium() else SIDEBAR_WIDE),
            expand=self._phone(),
            content=ft.Column([
                self.side_header,
                ft.Divider(height=1),
                self.side_content,
            ], spacing=2, expand=True),
            bgcolor=T("bg_side"), padding=6,
        )
        return self.side_panel

    # Activity destinations shared by the wide-screen left rail and the
    # phone bottom NavigationBar. Before this existed, six of the nine
    # sidebar views (git/search/remote/extensions/runtimes/myket) had NO
    # UI entry point at all.
    ACTIVITY_ICONS = NAV_DESTS = [
        ("explorer",   ft.Icons.FOLDER_OUTLINED,   "activity_explorer"),
        ("search",     ft.Icons.SEARCH,            "activity_search"),
        ("git",        ft.Icons.CALL_SPLIT,         "activity_git"),
        ("remote",     ft.Icons.CLOUD_OUTLINED,    "activity_remote"),
        ("extensions", ft.Icons.EXTENSION,         "activity_extensions"),
        ("runtimes",   ft.Icons.DOWNLOAD_FOR_OFFLINE, "activity_run"),
        ("data",       ft.Icons.DATA_OBJECT,       "activity_data"),
        ("server",     ft.Icons.DNS_OUTLINED,     "activity_server"),
    ]

    def _build_activity_bar(self) -> ft.Control:
        self._activity_buttons: dict[str, ft.IconButton] = {}
        controls: list[ft.Control] = []
        for view, icon, tip in self.ACTIVITY_ICONS:
            def go(e, v=view):
                self.render_sidebar(v)
            btn = ft.IconButton(
                icon=icon, icon_size=20,
                tooltip=self.L(tip),
                selected=(view == "explorer"),
                on_click=go,
                style=ft.ButtonStyle(
                    padding=6,
                    shape=ft.RoundedRectangleBorder(radius=8),
                    bgcolor={
                        ft.ControlState.DEFAULT: "#333333",
                        ft.ControlState.HOVERED: "#3f3f3f",
                        ft.ControlState.SELECTED: "#094771",
                    },
                ),
            )
            self._activity_buttons[view] = btn
            controls.append(btn)
        return ft.Container(
            content=ft.Column(controls, alignment=ft.MainAxisAlignment.START,
                              spacing=2),
            width=52, bgcolor="#333333", padding=ft.Padding(0, 6, 0, 6),
        )

    def _set_activity_selection(self, view: str) -> None:
        for v, btn in getattr(self, "_activity_buttons", {}).items():
            btn.selected = (v == view)
            try:
                btn.update()
            except Exception:
                pass
        nav = getattr(self, "bottom_nav", None)
        if nav is not None:
            order = [v for v, _, _ in self.ACTIVITY_ICONS]
            if view in order:
                nav.selected_index = order.index(view)
                try:
                    nav.update()
                except Exception:
                    pass

    # MD3 bottom NavigationBar (phones): 80dp. 8 destinations is above the
    # 3-5 MD3 recommends, but they are the app's real views; labels show
    # only on the selected one to keep spacing generous.
    NAV_DESTS = ACTIVITY_ICONS

    def _build_bottom_nav(self) -> ft.Control:
        dests = [
            ft.NavigationBarDestination(icon=icon, label=self.L(tip)[:10])
            for _, icon, tip in self.NAV_DESTS
        ]
        def changed(e):
            view = self.NAV_DESTS[e.control.selected_index][0]
            self.open_side_sheet(view)
        self.bottom_nav = ft.NavigationBar(
            destinations=dests, selected_index=0, on_change=changed,
            bgcolor=T("bg_bar"), indicator_color="#094771",
            label_behavior=ft.NavigationBarLabelBehavior.ONLY_SHOW_SELECTED,
        )
        return self.bottom_nav

    def open_side_sheet(self, view: str) -> None:
        """Phone: open the chosen view as a modal bottom sheet over the
        editor (progressive disclosure — full editor width preserved).

        M3 sheet guidance applied: height ADAPTS to content (capped at
        72% viewport) so short panels (git status with 0 changes) don't
        float half-empty; drag handle + tap-outside + Esc all dismiss
        (BottomSheet dismissible=True gives the first two).

        The sheet embeds the LIVE side_content ListView (not a snapshot
        copy): render_sidebar/refresh_git/toggle mutations then appear
        in the open sheet immediately — this was the 'UI only updates
        after closing and reopening the subpage' bug. A control can only
        have one parent, so we re-parent it here and give the sheet its
        own mirrored header text; the wide-layout sidebar is hidden on
        phones anyway, so there is no second parent to fight over.
        """
        self.render_sidebar(view)
        self.side.visible = True
        self.side_sheet_view = view
        self.sheet_title = ft.Text(self.side_header.value, size=14,
                                   weight=ft.FontWeight.BOLD, color=T("text_bright"))
        holder = ft.Column([
            ft.Row([
                self.sheet_title,
                ft.Container(expand=True),
                ft.IconButton(icon=ft.Icons.CLOSE, icon_size=20,
                              width=44, height=44,
                              icon_color=T("text_icon"),
                              on_click=lambda e: self.close_side_sheet()),
            ], spacing=2, height=48),
            ft.Divider(height=1, color=T("bg_divider")),
            ft.Container(content=self.side_content, expand=True),
        ], spacing=0, tight=True)
        # adaptive height: ~52px per rendered row, capped at 72% of the
        # page (fallback 480 when page metrics aren't available headless)
        try:
            max_h = self.page.height * 0.72
        except Exception:
            max_h = 480
        rows = len(self.side_content.controls)
        holder.height = min(max(220, 56 + rows * 52), max_h)
        self.side_sheet = ft.BottomSheet(
            content=ft.Container(content=holder, bgcolor=T("bg_side"),
                                padding=ft.Padding(8, 4, 8, 8)),
            dismissible=True, show_drag_handle=True,
            on_dismiss=lambda e: self.close_side_sheet(False),
        )
        try:
            self.page.show_dialog(self.side_sheet)
        except Exception as exc:
            self.ctx.log(f"side sheet: {exc}")

    def close_side_sheet(self, update: bool = True) -> None:
        sheet = getattr(self, "side_sheet", None)
        if sheet is not None:
            try:
                self.page.pop_dialog()
            except Exception:
                pass
            self.side_sheet = None
        self.side.visible = False

    def _build_editor_area(self) -> ft.Control:
        self.tabs_row = ft.Row(spacing=2, scroll=ft.ScrollMode.AUTO)
        self.native_editor = self._make_native_editor()
        self.editor_container = ft.Container(
            content=self.native_editor, expand=True, bgcolor=T("bg_editor"))
        self.placeholder = self._make_placeholder()
        # BUG fixed: the stack used to hold ONLY the placeholder; the
        # native editor container was created but never added, so after
        # opening a file the empty-state splash stayed on screen forever
        # and nothing could be edited. Both children live in the stack;
        # open_doc()/close_tab() flip their visibility.
        self.editor_stack = ft.Stack(
            [self.editor_container, self.placeholder], expand=True)
        self.editor_container.visible = False
        self.placeholder.visible = True
        # swipe between open tabs (mobile IDE convention — Acode/VS Code
        # mobile users swipe the editor to switch files). GestureDetector
        # wraps the whole editor column so taps still reach the editor.
        self.tabs_bar = ft.Container(content=self.tabs_row, height=38,
                                     bgcolor=T("bg_side"))
        gest = ft.GestureDetector(
            content=ft.Column([
                self.tabs_bar,
                self.editor_stack,
            ], spacing=0, expand=True),
            drag_interval=60,
            on_horizontal_drag_end=self._swipe_tabs_end,
            on_horizontal_drag_start=self._swipe_tabs_start,
        )
        self._swipe_dx = 0.0
        return gest

    def _swipe_tabs_start(self, e) -> None:
        self._swipe_dx = float(getattr(e, "dx", 0) or 0)

    def _swipe_tabs_end(self, e) -> None:
        dx = float(getattr(e, "dx", 0) or 0)
        if abs(dx) < 80:      # threshold: 80px ≈ intentional swipe
            return
        n = len(self._open_tabs)
        if n < 2:
            return
        try:
            i = self._open_tabs.index(self._active_tab)
        except ValueError:
            return
        # swipe right (dx>0) -> previous, left -> next, wrapping around
        step = -1 if dx > 0 else 1
        nxt = self._open_tabs[(i + step) % n]
        self.activate_tab(nxt)
        self._flash(f"{nxt.rsplit('/', 1)[-1]}")

    def _make_placeholder(self) -> ft.Control:
        return ft.Container(
            content=ft.Column([
                ft.Icon(ft.Icons.CODE, size=44, color="#555"),
                ft.Text(self.L("empty_side"), color=T("text_meta")),
                ft.FilledButton(self.L("open_editor_full"),
                                  icon=ft.Icons.OPEN_IN_NEW,
                                  on_click=self.open_monaco),
                ft.OutlinedButton(self.L("open_workspace"),
                                  on_click=self.pick_workspace),
                ft.OutlinedButton(self.L("new_project"),
                                  on_click=self.new_project),
            ], alignment=ft.MainAxisAlignment.CENTER, spacing=10),
            alignment=ft.Alignment(0, 0), expand=True, bgcolor=T("bg_editor"))

    def _make_native_editor(self) -> ft.Control:
        """Flet-native fallback editor with symbol keybar and line numbers."""
        self.native_text = ft.TextField(
            multiline=True, expand=True, min_lines=8,
            text_style=ft.TextStyle(font_family="monospace",
                                     size=self.ctx.settings.get("font_size", 14)),
            border=ft.Border(),
            content_padding=ft.Padding(8,8,8,8),
            bgcolor=ft.Colors.TRANSPARENT,
            on_change=self._native_changed,
        )
        self.keybar = self._make_keybar()
        return ft.Column([self.native_text, self.keybar], spacing=0, expand=True)

    # Acode-style QuickTools: two swipeable rows of code keys above the
    # keyboard. Row 1: brackets & punctuation (the exact keys that are
    # tedious on phone keyboards — Acode's research-backed choice); row 2:
    # navigation + edit commands as 40dp touch targets (NN/g: ≥1cm-ish
    # with 4dp gaps; WCAG 24px+ easily cleared).
    KEY_ROW_SYMBOLS = ["{", "}", "(", ")", "[", "]", "<", ">",
                       ";", ":", "=", "=>", "!", "?", "&", "|", "*",
                       "/", "+", "-", "_", "#", "%", "$", "@", '"', "'"]
    KEY_ROW_CMDS = [("←", "left"), ("→", "right"), ("↑", "up"), ("↓", "down"),
                    ("Home", "home"), ("End", "end"),
                    ("Tab", "tab"), ("Save", "save"), ("Undo", "undo"),
                    ("⌕", "find")]

    def _make_keybar(self) -> ft.Control:
        def key(label: str, action: str, mono: bool = True):
            def act(e, a=action):
                self._keybar_action(a, label)
            return ft.Container(
                content=ft.Text(label, size=15 if mono else 12,
                                selectable=False, color=T("text_bright"),
                                weight=ft.FontWeight.BOLD if not mono else None),
                bgcolor=T("bg_divider"), border_radius=6,
                # 44px targets (Material 48dp guidance; 44 = WCAG floor).
                # Width grows too — the row already scrolls horizontally,
                # so widening costs nothing but mis-taps.
                width=44 if mono else None,
                height=44, alignment=ft.Alignment(0, 0),
                padding=ft.Padding(2, 0, 2, 0),
                on_click=act,
            )
        sym_row = ft.Row(
            controls=[key(s, "insert") for s in self.KEY_ROW_SYMBOLS],
            wrap=False, scroll=ft.ScrollMode.AUTO, spacing=4, tight=True)
        cmd_row = ft.Row(
            controls=[key(lbl, act, mono=False)
                      for lbl, act in self.KEY_ROW_CMDS],
            wrap=False, scroll=ft.ScrollMode.AUTO, spacing=4, tight=True)
        return ft.Container(
            content=ft.Column([sym_row, cmd_row], spacing=4, tight=True),
            bgcolor=T("bg_tab"), padding=ft.Padding(4, 4, 4, 4))

    def _keybar_action(self, action: str, label: str) -> None:
        """Execute a keybar key against the native editor. 'insert' types
        the label; arrows/home/end move the cursor; tab indents; save/undo/
        find trigger the real commands."""
        try:
            tf = self.native_text
            if action == "insert":
                tf.value = (tf.value or "") + label
                tf.update()
                if self._active_tab and self.ctx.docs:
                    doc = self.ctx.docs.docs.get(self._active_tab)
                    if doc:
                        doc.set_text(tf.value or "")
                return
            if action in ("left", "right", "up", "down", "home", "end"):
                # flet has no direct cursor API on TextField; use the
                # browser-side behavior only in Monaco. In the native
                # fallback, arrows act on the text field via keyboard
                # simulation is unavailable — so fall back to no-op with
                # status hint. (The Monaco page implements full keybar.)
                self.set_status("use ←→↑↓ inside Monaco editor")
                return
            if action == "tab":
                tf.value = (tf.value or "") + "    "
                tf.update()
                return
            if action == "save":
                if self._active_tab and self.ctx.docs:
                    self.ctx.docs.save(self._active_tab)
                    self._flash("saved")
                return
            if action == "undo":
                self.set_status("undo unavailable in fallback editor")
                return
            if action == "find":
                self.set_status("find inside Monaco editor")
                return
        except Exception as exc:
            self._flash(f"keybar: {exc}")

    def _native_changed(self, e) -> None:
        if self._active_tab and self.ctx.docs:
            doc = self.ctx.docs.docs.get(self._active_tab)
            if doc:
                doc.set_text(self.native_text.value or "")

    def _build_bottom_panel(self) -> ft.Control:
        self.terminal_view = ft.ListView(expand=True, spacing=2, padding=8,
                                         auto_scroll=True)
        self.output_view = ft.ListView(expand=True, spacing=2, padding=8,
                                       auto_scroll=True)
        self.term_input = ft.TextField(
            hint_text="python manage.py runserver…",
            dense=True, on_submit=self.term_submit, expand=True)
        self.bottom_tabs = ft.Tabs(
            length=2,
            selected_index=0,
            # expand=True: the Tabs must take all remaining height of the
            # fixed-height bottom panel. Without it the TabBarView gets an
            # UNBOUNDED height and Flutter refuses to render it ("Error
            # displaying TabBarView: height is unbounded") — the terminal
            # and output panes never showed and the panel was dead.
            expand=True,
            content=ft.Column(controls=[
                ft.TabBar(tabs=[
                    ft.Tab(label=self.L("terminal")),
                    ft.Tab(label=self.L("output")),
                ]),
                # expand=True on the TabBarView gives it the bounded
                # height of this Column (the panel below the TabBar).
                ft.TabBarView(controls=[
                    ft.Column([ft.Row([
                        self.term_input,
                        ft.IconButton(ft.Icons.TERMINAL,
                                      on_click=self.launch_termux),
                    ]), self.terminal_view], expand=True, spacing=4),
                    ft.Container(content=self.output_view,
                                 expand=True, bgcolor=T("bg_bar")),
                ], expand=True),
            ], expand=True),
        )
        return ft.Container(
            content=ft.Column([
                ft.Row([
                    ft.TextButton(self.L("terminal"),
                                  on_click=lambda e: self.show_bottom("terminal"),
                                  style=ft.ButtonStyle(padding=ft.Padding(8, 0, 8, 0))),
                    ft.TextButton(self.L("output"),
                                  on_click=lambda e: self.show_bottom("output"),
                                  style=ft.ButtonStyle(padding=ft.Padding(8, 0, 8, 0))),
                    ft.Container(expand=True),
                    ft.IconButton(ft.Icons.KEYBOARD_ARROW_DOWN, icon_size=18,
                                  width=44, height=44,
                                  style=ft.ButtonStyle(padding=0),
                                  on_click=self.toggle_bottom,
                                  tooltip=self.L("collapse")),
                    # real close: hides the panel completely (reopen via the
                    # appbar terminal icon) — the panel used to permanently
                    # eat 240px of editor height with no way out
                    ft.IconButton(ft.Icons.CLOSE, icon_size=18,
                                  width=44, height=44,
                                  style=ft.ButtonStyle(padding=0),
                                  on_click=self.close_bottom,
                                  tooltip=self.L("close")),
                ], spacing=2, height=34),
                self.bottom_tabs,
            ], spacing=0),
            height=240, bgcolor=T("bg_bar"),
        )

    def show_bottom(self, view: str) -> None:
        self.bottom_tabs.selected_index = 0 if view == "terminal" else 1
        try:
            self.bottom_tabs.update()
        except Exception:
            pass

    def toggle_bottom(self, e=None) -> None:
        """Collapse/expand the terminal panel between header-only and full."""
        self.bottom.height = 34 if self.bottom.height and self.bottom.height > 60 else 240
        try:
            self.bottom.update()
        except Exception:
            pass

    def close_bottom(self, e=None) -> None:
        """Hide the bottom panel entirely (reopen from the appbar terminal
        icon). On phones the panel now STARTS closed so the editor keeps
        its height; output arriving while closed flashes the status bar."""
        self.bottom.visible = False
        self._bottom_flash = False
        try:
            self.bottom.update()
        except Exception:
            pass
        self._sync_terminal_btn()

    def open_bottom(self, view: str = "terminal") -> None:
        self.bottom.visible = True
        self.show_bottom(view)
        try:
            self.bottom.update()
        except Exception:
            pass
        self._sync_terminal_btn()

    def _sync_terminal_btn(self) -> None:
        btn = getattr(self, "term_toggle_btn", None)
        if btn is not None:
            btn.icon = (ft.Icons.TERMINAL_OUTLINED if self.bottom.visible
                        else ft.Icons.TERMINAL)
            btn.tooltip = (self.L("terminal") if not self.bottom.visible
                          else self.L("close") + " " + self.L("terminal"))
            try:
                btn.update()
            except Exception:
                pass

    def toggle_terminal_panel(self, e=None) -> None:
        """Appbar terminal icon: open when hidden, close when shown."""
        if self.bottom.visible:
            self.close_bottom()
        else:
            self.open_bottom("terminal")

    def apply_theme(self) -> None:
        """Re-skin ALL themed chrome after a theme-mode switch, in place.

        Theme used to need an app reload: colors resolved once at build
        time and were hardcoded dark. Now every surface reads T(token),
        so we re-assign the leaf properties on the stored control
        references, rebuild the token-heavy leaf views (sidebar content,
        tabs), and one page.update() commits everything.
        """
        try:
            self.side_panel.bgcolor = T("bg_side")
            self.appbar.bgcolor = T("bg_appbar")
            self.editor_container.bgcolor = T("bg_editor")
            if getattr(self, "tabs_bar", None) is not None:
                self.tabs_bar.bgcolor = T("bg_side")
            if getattr(self, "bottom_nav", None) is not None:
                self.bottom_nav.bgcolor = T("bg_bar")
            if self.bottom is not None:
                self.bottom.bgcolor = T("bg_bar")
            if getattr(self, "placeholder", None) is not None:
                self.placeholder.bgcolor = T("bg_editor")
            # token-heavy leaf views rebuild with the new palette
            self.render_sidebar(self.side_view)
            self._render_tabs()
            self.page.update()
        except Exception as exc:
            self.ctx.log(f"apply_theme: {exc}")

    def _page_keyboard(self, e: ft.KeyboardEvent) -> None:
        """Esc: close open sheet/panel (M3: scrim tap & Esc both dismiss).
        Ctrl+K opens the command palette (research: palette hint in the
        chrome makes scattered actions discoverable).
        Ctrl+S / Ctrl+P / Ctrl+F reach the editor through its own
        handlers; only sheet/panel state lives here."""
        if e.key == "k" and (e.ctrl or e.meta):
            self.open_palette()
            return
        # Ctrl+S: save all dirty docs (editor-owned Ctrl+S only fires when
        # the Monaco web view itself has focus; this covers the rest)
        if e.key == "s" and (e.ctrl or e.meta):
            self._palette_save_all()
            return
        # Ctrl+P: quick-open file list from the workspace tree
        if e.key == "p" and (e.ctrl or e.meta) and not e.shift:
            self.open_palette()
            return
        # Ctrl+Shift+F: grep across workspace
        if e.key == "F" and (e.ctrl or e.meta) and e.shift:
            self.render_sidebar("search")
            return
        if e.key == "Escape":
            if getattr(self, "side_sheet", None) is not None:
                self.close_side_sheet()
            elif getattr(self, "palette_dlg", None) is not None:
                self._close_palette()
            elif getattr(self, "bottom", None) is not None \
                    and self.bottom.visible:
                self.close_bottom()

    # ============================================================ palette
    def _palette_actions(self) -> list[dict]:
        """All runnable commands with icons + localized labels."""
        L = self.L
        acts = [
            ("run_file", ft.Icons.PLAY_ARROW, self.run_active),
            ("new_file", ft.Icons.INSERT_DRIVE_FILE_OUTLINED, self.new_file),
            ("new_folder", ft.Icons.CREATE_NEW_FOLDER_OUTLINED,
             self.new_folder),
            ("new_project", ft.Icons.FOLDER_OPEN, self.new_project),
            ("open_workspace", ft.Icons.FOLDER_OPEN, self.pick_workspace),
            ("save", ft.Icons.SAVE_OUTLINED, self._palette_save_all),
            ("terminal", ft.Icons.TERMINAL, self.toggle_terminal_panel),
            ("activity_git", ft.Icons.CALL_SPLIT, self._palette_git),
            ("activity_search", ft.Icons.SEARCH, self._palette_search),
            ("activity_remote", ft.Icons.DNS_OUTLINED, self._palette_remote),
            ("activity_extensions", ft.Icons.EXTENSION,
             lambda e: self.render_sidebar("extensions")),
            ("activity_run", ft.Icons.SETTINGS_APPLICATIONS,
             lambda e: self.render_sidebar("runtimes")),
            ("activity_data", ft.Icons.DATA_OBJECT,
             lambda e: self.render_sidebar("data")),
            ("activity_server", ft.Icons.CLOUD_OUTLINED,
             lambda e: self.render_sidebar("server")),
            ("activity_myket", ft.Icons.STOREFRONT,
             lambda e: self.render_sidebar("myket")),
            ("settings", ft.Icons.SETTINGS, self.open_settings),
        ]
        return [{"label": L(k), "icon": ic, "fn": fn}
                for k, ic, fn in acts]

    def _palette_save_all(self, e=None) -> None:
        if self.ctx.docs:
            n = self.ctx.docs.save_all()
            self._flash(f"saved {n} files" if n else "nothing to save")

    def _palette_git(self, e=None) -> None:
        self.render_sidebar("git")
        self.refresh_git()

    def _palette_search(self, e=None) -> None:
        self.render_sidebar("search")

    def _palette_remote(self, e=None) -> None:
        self.render_sidebar("remote")

    @staticmethod
    def _fuzzy(query: str, label: str) -> bool:
        """Case-insensitive subsequence match ('nsf' matches 'New File')."""
        q = query.lower()
        s = label.lower()
        i = 0
        for ch in s:
            if i < len(q) and ch == q[i]:
                i += 1
        return i == len(q)

    def open_palette(self, e=None) -> None:
        """Command palette overlay: fuzzy search over every command."""
        query = ft.TextField(hint_text="Search commands…", dense=True,
                             autofocus=True, on_submit=self._palette_run_first)
        results = ft.ListView(expand=True, spacing=0, height=300)
        state = {"q": "", "results": results, "query": query}

        def refresh():
            results.controls.clear()
            q = state["q"]
            matches = [a for a in self._palette_actions()
                       if self._fuzzy(q, a["label"])]
            if not matches:
                results.controls.append(
                    ft.Text("No matching command", color=T("text_meta"), size=12))
            for a in matches:
                results.controls.append(ft.Container(
                    content=ft.Row([
                        ft.Icon(a["icon"], size=18, color=T("text_meta")),
                        ft.Text(a["label"], size=13, color=T("text_main"),
                                expand=True),
                    ], tight=True),
                    padding=ft.Padding(10, 8, 10, 8),
                    on_click=lambda ev, fn=a["fn"]: self._palette_exec(fn),
                    ink=True))
            try:
                results.update()
            except Exception:
                pass

        def on_change(ev):
            state["q"] = ev.control.value or ""
            refresh()

        query.on_change = on_change
        refresh()
        dlg = ft.AlertDialog(
            title=query, content=results,
            on_dismiss=lambda e: self._close_palette(False))
        self.palette_dlg = dlg
        try:
            self.page.show_dialog(dlg)
        except Exception as exc:
            self.ctx.log(f"palette: {exc}")

    def _palette_run_first(self, e=None) -> None:
        """Enter in the search field runs the top match."""
        results = [c for c in (getattr(self, "palette_dlg", None) and
                               self.palette_dlg.content.controls or [])]
        # first Container with an on_click
        for c in results:
            if isinstance(c, ft.Container) and c.on_click:
                self._palette_exec(
                    lambda: c.on_click(None))
                return

    def _palette_exec(self, fn) -> None:
        self._close_palette()
        try:
            fn(None)
        except Exception as exc:
            self._report_exc("palette", exc)

    def _close_palette(self, update: bool = True) -> None:
        if getattr(self, "palette_dlg", None) is not None:
            try:
                self.page.pop_dialog()
            except Exception:
                pass
            self.palette_dlg = None

    # ============================================================ lifecycle
    def on_mount(self, page: ft.Page) -> None:
        self.page = page
        page.title = "TakIDE"
        # sync the token palette with the SAVED mode before any view
        # builds/rebuilds happen (build() already ran with defaults —
        # re-skin once mounted so a light-theme user starts light)
        set_theme_mode(self.ctx.settings.get("theme_mode", "dark"))
        page.theme_mode = (ft.ThemeMode.DARK if
                           self.ctx.settings.get("theme_mode", "dark") != "light"
                           else ft.ThemeMode.LIGHT)
        page.rtl = self.ctx.lang() == "fa"
        # hardware-keyboard support (M3/flet convention): Esc closes the
        # open side sheet (sheet-on-mobile is the nav surface; desktops and
        # phones-with-keyboard get the expected dismissal key)
        page.on_keyboard = self._page_keyboard
        for topic, handler in (
            (EV_STATUS, self._ev_status),
            (EV_LOG_LINE, self._ev_log),
            (EV_GIT_STATE, self._ev_git),
            (EV_TERMUX_STATE, self._ev_termux),
            (EV_RUNTIME_INSTALLING, self._ev_rt_installing),
            (EV_RUNTIME_READY, self._ev_rt_ready),
            (EV_EXT_INSTALLED, self._ev_ext),
            (EV_RUN_FINISHED, self._ev_run_fin),
            # dirty-dot ↔ X in tabs (VS Code convention)
            (EV_DOC_MODIFIED, self._ev_doc_change),
            (EV_DOC_SAVED, self._ev_doc_change),
        ):
            bus.subscribe(topic, handler)
        self._refresh_termux_badge()
        self.render_sidebar("explorer")
        # autosave loop
        page.run_task(self._autosave_loop)
        # open last workspace
        last = self.ctx.settings.get("recent_workspaces", [])
        if last and Path(last[0]).is_dir():
            self.ctx.open_workspace(last[0])
            self.render_sidebar("explorer")
            # read-only shared-storage workspace: offer the fix NOW
            # (old behavior buried it in a status line; the user then hit
            # EPERM at new-file time with no visible way out)
            if not getattr(self.ctx, "shared_storage_writable", True):
                self.offer_workspace_migration("startup")

    async def _autosave_loop(self) -> None:
        mins = float(self.ctx.settings.get("auto_save_minutes", 2))
        while True:
            await asyncio.sleep(max(mins * 60, 15))
            if self.ctx.docs:
                saved = self.ctx.docs.autosave_tick(mins * 60 * 0.8)
                if saved:
                    self.set_status(f"auto-saved {len(saved)}")
            # git view auto-refresh (pull-to-refresh equivalence: the
            # status view holds frequently-changing data; flet has no
            # built-in PTR gesture, so poll cheaply while it is visible)
            if self.side_view == "git" and self.ctx.git:
                try:
                    state = self.ctx.git.status().as_dict()
                    self._git_state_cached = state
                    bus.publish(EV_GIT_STATE, state=state)
                except Exception:
                    pass

    # ================================================================= events
    def _ev_status(self, p: dict) -> None:
        self.set_status(p.get("message", ""))

    def _ev_log(self, p: dict) -> None:
        line = p.get("line", "")
        self._terminal_lines.append(line)
        self._append_list(self.terminal_view, line)
        self._append_list(self.output_view, line)
        # panel hidden (phone default): tease the last line in the status
        # bar so output is not silently invisible
        if not self.bottom.visible:
            self.set_status(line[-90:])

    def _ev_doc_change(self, p: dict) -> None:
        """Dirty dot appears/disappears on the tab + save chip updates."""
        path = p.get("path", "")
        if path and path in self._open_tabs:
            self._refresh_tab_dirty()
        self._refresh_save_chip()

    def _ev_git(self, p: dict) -> None:
        state = p.get("state") or {}
        if state.get("branch"):
            self.branch_badge.value = f"⑂ {state['branch']}"
            try:
                self.branch_badge.update()
            except Exception:
                pass

    def _ev_termux(self, p: dict) -> None:
        self._refresh_termux_badge()

    def _ev_rt_installing(self, p: dict) -> None:
        self.set_status(self.L("runtime_installing", name=p.get("name", "")))

    def _ev_rt_ready(self, p: dict) -> None:
        self.set_status(self.L("runtime_ready",
                               name=p.get("runtime", ""),
                               version=p.get("version", "")))
        self.render_sidebar("runtimes")

    def _ev_ext(self, p: dict) -> None:
        self.set_status(f"{p.get('ext')} {p.get('version','')} " +
                        self.L("installed"))

    def _ev_run_fin(self, p: dict) -> None:
        self.set_status(f"exit {p.get('code')}")

    def _append_list(self, view: ft.ListView, text: str) -> None:
        try:
            view.controls.append(ft.Text(text, size=12, selectable=True,
                                         color="#c9c9c9",
                                         font_family="monospace"))
            if len(view.controls) > 800:
                del view.controls[:-800]
            view.update()
        except Exception:
            pass

    def set_status(self, msg: str) -> None:
        self.status_text.value = msg
        try:
            self.status_text.update()
        except Exception:
            pass

    def _refresh_termux_badge(self) -> None:
        d = self.ctx.termux.describe()
        self.termux_badge.value = "T✔" if d["available"] else "T—"
        self.termux_badge.color = "#7bc74d" if d["available"] else "#666"
        try:
            self.termux_badge.update()
        except Exception:
            pass

    # ================================================================ actions
    # Material 3 window-size classes: compact <600dp, medium 600–839,
    # expanded >=840. The old binary phone/desktop cut at 700 left small
    # tablets in landscape (700-840) with full desktop chrome.
    def _phone(self) -> bool:
        """Compact class: bottom NavigationBar + side sheets."""
        try:
            return self.page.width < 600
        except Exception:
            return True

    def _medium(self) -> bool:
        """Medium class: keep the wide layout but with a narrower
        sidebar so the editor keeps usable width on small tablets."""
        try:
            return 600 <= self.page.width < 840
        except Exception:
            return False

    def _apply_size_class(self) -> None:
        """Reflow on width class change (sidebar width, keybar on/off)."""
        w = SIDEBAR_WIDE if not self._medium() else 200
        try:
            self.side_panel.width = w
            self.side_panel.update()
        except Exception:
            pass

    def open_monaco(self, e=None) -> None:
        """Launch the full-screen Monaco editing surface (in-app web view).

        Waits for the loopback server /health first: on slower devices the
        WebView can open before the server thread has bound its port, and
        the user sees an inscrutable net::-ERR_CONNECTION_REFUSED page.
        """
        async def go():
            import urllib.request
            url = f"http://127.0.0.1:{self.ctx.port}/health"
            for _ in range(30):
                try:
                    urllib.request.urlopen(url, timeout=1).read()
                    break
                except Exception:
                    await asyncio.sleep(0.2)
            else:
                self.set_status(self.L("error") + ": editor server not ready")
                return
            try:
                await self.ctx.url_launcher.launch_url(
                    f"http://127.0.0.1:{self.ctx.port}/pages/editor.html",
                    mode=ft.LaunchMode.IN_APP_WEB_VIEW,
                    web_view_configuration=ft.WebViewConfiguration(
                        enable_javascript=True, enable_dom_storage=True))
            except Exception as exc:
                # e.g. no WebView provider on the device — say so instead of
                # appearing to do nothing.
                self.set_status(f"{self.L('error')}: {exc}")
        self.page.run_task(go)
        self.set_status(self.L("open_editor_full"))

    def pick_workspace(self, e=None) -> None:
        async def go():
            p = await self.ctx.pick_directory()
            if p:
                self.ctx.open_workspace(p)
                self.render_sidebar("explorer")
        self.page.run_task(go)

    def new_project(self, e=None) -> None:
        async def go():
            try:
                name = await self.prompt(self.L("new_project"), "hello-world")
                if not name:
                    return
                # safe default root: app-private on Android (never the
                # scoped /storage/emulated dir where creates EPERM)
                root = Path(default_workspace_root()) / name
                root.mkdir(parents=True, exist_ok=True)
                (root / "main.py").write_text(
                    'print("hello from TakIDE")\n', "utf-8")
                (root / "README.md").write_text(
                    f"# {name}\n\nCreated with TakIDE on Android.\n", "utf-8")
                self.ctx.open_workspace(str(root))
                self.render_sidebar("explorer")
            except Exception as exc:
                self._report_exc("new_project", exc)
        self.page.run_task(go)

    def run_active(self, e=None) -> None:
        if not self._active_tab:
            self.set_status(self.L("error") + ": no file")
            return
        path = self._active_tab
        self.open_bottom("output")   # show the run output where it lands
        def worker():
            res = self.ctx.run_file(path)
            if res.get("needs_install"):
                self._maybe_install(res["needs_install"], res.get("prompt", ""))
        threading.Thread(target=worker, daemon=True).start()

    def _maybe_install(self, rid: str, prompt: str) -> None:
        async def go():
            ok = await self.confirm(prompt, self.L("install"))
            if ok:
                def worker():
                    res = self.ctx.install_runtime(rid)
                    if not res.get("ok"):
                        # real reason on screen + log (old code dropped it)
                        self._flash(f"{self.L('error')}: "
                                    f"{res.get('error', 'install failed')}")
                    else:
                        self._flash(f"{rid}: "
                                    f"{(res.get('output') or '')[-120:]}")
                threading.Thread(target=worker, daemon=True).start()
        self.page.run_task(go)

    # ============================================================= terminal
    def term_submit(self, e) -> None:
        cmd = (e.control.value or "").strip()
        if not cmd:
            return
        e.control.value = ""
        try:
            e.control.update()
        except Exception:
            pass
        self.ctx.log(f"$ {cmd}")
        def worker():
            # remote shell mode: every typed line runs on the SSH host
            if getattr(self, "_term_target", "local") == "remote" \
                    and self.ctx.remote is not None:
                try:
                    res = self.ctx.remote.run(cmd, timeout=120)
                    for ln in ((res.get("out") or "") + (res.get("err") or "")
                               ).splitlines():
                        self.ctx.log(ln)
                    self.ctx.log(f"exit {res.get('code')}")
                except Exception as exc:
                    self.ctx.log(f"ssh: {exc}")
                return
            if self.ctx.termux.available and self.ctx.termux.is_agent_up():
                out = self.ctx.termux.exec_shell(
                    cmd, cwd=self.ctx.workspace_root,
                    line_cb=lambda ln: self.ctx.log(ln))
                if out is None:
                    self.ctx.log("termux agent unreachable; run local")
                else:
                    return
            import subprocess
            try:
                cp = subprocess.run(cmd, shell=True, cwd=self.ctx.workspace_root,
                                   capture_output=True, text=True, timeout=120)
                for ln in ((cp.stdout or "") + (cp.stderr or "")).splitlines():
                    self.ctx.log(ln)
            except Exception as exc:
                self.ctx.log(str(exc))
        threading.Thread(target=worker, daemon=True).start()

    def launch_termux(self, e=None) -> None:
        """Start the bridge agent inside Termux (RUN_COMMAND intent)."""
        def worker():
            ok = self.ctx.termux.start_agent_via_intent()
            self.ctx.log("termux agent: " + ("starting" if ok else
                         "not available (install Termux + Termux:Tasker)"))
        threading.Thread(target=worker, daemon=True).start()

    # ============================================================== dialogs
    async def prompt(self, title: str, default: str = "") -> Optional[str]:
        out: dict = {}
        field = ft.TextField(value=default, autofocus=True)

        async def done(e=None):
            out["value"] = field.value
            self.page.pop_dialog()

        dlg = ft.AlertDialog(
            title=ft.Text(title), content=field,
            actions=[ft.TextButton(self.L("ok"), on_click=done),
                      ft.TextButton(self.L("cancel"),
                                    on_click=lambda e: self.page.pop_dialog())])
        self.page.show_dialog(dlg)
        for _ in range(600):  # wait up to 60 s
            await asyncio.sleep(0.1)
            if "value" in out:
                return out["value"]
        return None

    async def confirm(self, text: str, ok_text: str = "OK") -> bool:
        out: dict = {}

        async def done(e=None):
            out["ok"] = True
            self.page.pop_dialog()

        dlg = ft.AlertDialog(
            title=ft.Text(text),
            actions=[ft.TextButton(ok_text, on_click=done),
                     ft.TextButton(self.L("cancel"),
                                   on_click=lambda e: self.page.pop_dialog())])
        self.page.show_dialog(dlg)
        for _ in range(600):
            await asyncio.sleep(0.1)
            if "ok" in out:
                return True
        return False

    # =============================================================== sidebar

    def _empty_state(self, icon, message: str, action_lbl: str = "",
                     action=None) -> list[ft.Control]:
        """Consistent empty state (research: orient + one clear action
        beats a blank panel). Reused by extensions/remote/... panels."""
        out = [ft.Container(
            content=ft.Column([
                ft.Icon(icon, size=32, color="#666"),
                ft.Text(message, size=11, color=T("text_meta")),
            ], spacing=6, horizontal_alignment=ft.CrossAxisAlignment.CENTER,
               tight=True),
            padding=ft.Padding(0, 18, 0, 18))]
        if action_lbl and action:
            out.append(ft.OutlinedButton(action_lbl, on_click=action))
        return out

    def offer_workspace_migration(self, where: str = "new_file") -> None:
        """Guided EPERM fix. Shown when a write fails with PermissionError
        on shared storage (or right after opening a read-only workspace):
        one tap copies the workspace into app-private storage (always
        writable, no permissions needed); 'All files access' stays as the
        alternative for users who want to keep files in shared storage."""
        if getattr(self, "_migration_dlg_open", False):
            return
        self._migration_dlg_open = True
        # remember what the user was doing, so a successful grant-and-retry
        # can auto-complete the blocked action (new file) instead of
        # leaving them to start over
        self._grant_where = where

        # Idempotent close. Flet's pop_dialog() only sets open=False;
        # the dialog is REMOVED from the stack ~300ms later when the exit
        # animation finishes — that late removal fires on_dismiss. If
        # on_dismiss also popped, the pop targets the topmost OPEN dialog
        # and kills whatever opened on top (the all-files manual dialog
        # flashed shut in <1s on device for exactly this reason).
        state = {"popped": False}

        def close(e=None):
            if state["popped"]:
                return
            state["popped"] = True
            self._migration_dlg_open = False
            try:
                self.page.pop_dialog()
            except Exception:
                pass

        def dismissed(e=None):
            # framework already removed this dialog — NEVER pop here
            state["popped"] = True
            self._migration_dlg_open = False

        def migrate(e=None):
            close()

            def worker():
                new_root = self.ctx.migrate_workspace_to_app_storage()
                if new_root:
                    self._flash(f"migrated -> {new_root.rsplit('/', 1)[-1]}")
                    self.render_sidebar("explorer")
                else:
                    self._flash("migration failed — see log")
            threading.Thread(target=worker, daemon=True).start()

        async def grant(e=None):
            close()
            # Open the system "All files access" screen for THIS app via
            # the package:<applicationId> URI. The id MUST be the real
            # applicationId of the built APK (com.takide.takide — flet
            # derives it from pyproject's org="com.takide" + project
            # "TakIDE"); launching package:com.takide (a nonexistent
            # package) opened a dead settings page: no app, no toggle.
            # OEM ROMs (Xiaomi/Samsung/…) often resolve nothing for the
            # package: URI even with the right id, so the manual path
            # dialog ALWAYS follows as a fallback.
            from ..core.platform import APP_ID
            launched = False
            try:
                await self.ctx.url_launcher.launch_url(
                    f"package:{APP_ID}",
                    mode=ft.LaunchMode.EXTERNAL_APPLICATION)
                launched = True
            except Exception as exc:
                self.ctx.log(f"all-files launch: {exc}")
            # manual dialog is ALWAYS useful: on ROMs where the launch
            # worked it confirms the toggle name (varies by OEM), and
            # it carries the retry-after-grant action.
            self._show_all_files_manual(launched)

        dlg = ft.AlertDialog(
            title=ft.Text(self.L("error") + " — shared storage"),
            content=ft.Column([
                ft.Text("This workspace is in Android shared storage "
                        "(/storage/emulated/0), which blocks creating new "
                        "files without \"All files access\".", size=13,
                        color=T("text_main")),
                ft.Text("Migrate the workspace to app storage (always "
                        "writable, works immediately) or grant all-files "
                        "access in system settings.", size=12,
                        color=T("text_meta")),
            ], tight=True, spacing=6),
            actions=[
                ft.FilledButton("Migrate to app storage", on_click=migrate),
                ft.TextButton("Grant all-files access", on_click=grant),
                ft.TextButton(self.L("cancel"), on_click=close),
            ],
            on_dismiss=dismissed,   # framework removed it; no pop here
        )
        try:
            self.page.show_dialog(dlg)
        except Exception as exc:
            self._migration_dlg_open = False
            self.ctx.log(f"migration dialog: {exc}")

    def _show_all_files_manual(self, attempted_launch: bool = False) -> None:
        """Manual fallback for granting All files access.

        Shown after tapping 'Grant all-files access': the automatic
        package: deep link works only on some Android builds (AOSP-ish),
        and silently does nothing on many OEM ROMs — the user reported
        'no dialog opens'. This dialog ALWAYS gives the exact manual
        path, plus a retry that re-probes writes so the workspace
        unblocks without restarting the app."""
        from ..core.platform import is_android

        # suppress re-entrant offers while this dialog is up: a stray
        # EPERM (autosave etc.) must not stack a migration dialog on
        # top of this one
        self._migration_dlg_open = True
        state = {"popped": False}

        def close(e=None):
            if state["popped"]:
                return
            state["popped"] = True
            self._migration_dlg_open = False
            try:
                self.page.pop_dialog()
            except Exception:
                pass

        def dismissed(e=None):
            # framework already removed this dialog — never pop here
            state["popped"] = True
            self._migration_dlg_open = False

        def retry(e=None):
            close()

            def worker():
                # re-probe: can we create a file in the workspace now?
                ok = self.ctx.probe_workspace_writable()
                if ok:
                    self._flash("all-files access active — writes OK")
                    self.render_sidebar("explorer")
                    # auto-complete the action that was blocked when the
                    # permission error hit (new file creation): the user
                    # just spent minutes in settings — don't make them
                    # start over and tap "New file" again
                    where = getattr(self, "_grant_where", "")
                    if where == "new_file":
                        self.new_file()
                else:
                    self._flash("still read-only — check the toggle")
            threading.Thread(target=worker, daemon=True).start()

        intro = ("If the settings screen did not open automatically, "
                 "follow these steps:") if attempted_launch else \
                ("Open system settings and follow these steps:")
        dlg = ft.AlertDialog(
            title=ft.Text("Grant All files access"),
            content=ft.Column([
                ft.Text(intro, size=12, color=T("text_meta")),
                ft.Text("1. Open Android System Settings", size=13,
                        color=T("text_main")),
                ft.Text("2. Apps → Special app access → All files access",
                        size=13, color=T("text_main")),
                ft.Text("3. Find TakIDE in the list and tap it", size=13,
                        color=T("text_main")),
                ft.Text("4. Turn ON 'Allow management of all files' "
                        "(on some ROMs: 'Allow access to manage all files')",
                        size=13, color=T("text_main")),
                ft.Text("5. Return to TakIDE and tap 'Granted — retry'",
                        size=13, color=T("text_main")),
                ft.Text("Alternative route: Settings → Apps → TakIDE → "
                        "Permissions → 'Files and media' → 'Allow management "
                        "of all files'. (Names vary by ROM; the 'Special app "
                        "access' route above exists on Android 11+.)",
                        size=11, color=T("text_meta")),
                ft.Text("Tip: the 'Migrate to app storage' button in the "
                        "previous dialog works without any permission.",
                        size=11, color=T("text_meta")),
            ], tight=True, spacing=6, scroll=ft.ScrollMode.AUTO),
            actions=[
                ft.FilledButton("Granted — retry", on_click=retry),
                ft.TextButton(self.L("cancel"), on_click=close),
            ],
            on_dismiss=dismissed,   # framework removed it; no pop here
        )
        try:
            self.page.show_dialog(dlg)
        except Exception as exc:
            self.ctx.log(f"all-files manual dialog: {exc}")

    def _skeleton_rows(self, n: int = 5) -> list[ft.Control]:
        """Skeleton placeholder rows (perceived-speed research: users judge
        skeletons ~20-30% faster than blank panels for the same wait).
        Used while worker threads (git status, remote browse) load."""
        rows = []
        widths = [220, 180, 200, 160, 190, 210, 150]
        for i in range(n):
            rows.append(ft.Container(
                content=ft.Container(
                    width=widths[i % len(widths)], height=12,
                    bgcolor="#3a3a3a", border_radius=4),
                padding=ft.Padding(0, 10, 0, 10)))
        return rows

    def _show_skeleton(self, view: str) -> None:
        """Immediately render skeletons, then replace when data lands."""
        self.side_content.controls.clear()
        self.side_content.controls.extend(self._skeleton_rows())
        try:
            self.side_panel.update()
        except Exception:
            pass

    def render_sidebar(self, view: str) -> None:
        self.side_view = view
        self._set_activity_selection(view)
        self.side_header.value = self.L({
            "explorer": "activity_explorer",
            "git": "activity_git",
            "remote": "activity_remote",
            "extensions": "activity_extensions",
            "runtimes": "activity_run",
            "search": "activity_search",
            "data": "activity_data",
            "server": "activity_server",
            "myket": "activity_myket",
        }.get(view, "activity_explorer"))
        self.side_content.controls.clear()
        builder = {
            "explorer": self._side_explorer,
            "git": self._side_git,
            "remote": self._side_remote,
            "extensions": self._side_extensions,
            "runtimes": self._side_runtimes,
            "search": self._side_search,
            "data": self._side_data,
            "server": self._side_server,
            "myket": self._side_myket,
        }[view]
        self.side_content.controls.extend(builder())
        try:
            self.side_panel.update()
        except Exception:
            pass
        # sheet open on phones: the sheet hosts the SAME live
        # side_content ListView, so refresh its title + container.
        # (Fixed: updates used to land on the hidden wide-layout panel
        # only — 'changes show after closing and reopening the subpage'.)
        if getattr(self, "side_sheet", None) is not None:
            try:
                self.sheet_title.value = self.side_header.value
                self.side_sheet.update()
            except Exception:
                pass

    def _side_explorer(self) -> list[ft.Control]:
        if not self.ctx.tree:
            return [ft.Text(self.L("empty_side"), color=T("text_meta"), size=12)]
        # 44px touch targets (Material 48dp guidance, 44 = WCAG floor).
        # Visual density comes from icon_size=15, NOT from shrinking the
        # tappable box — 30px targets were the miss-tap complaints.
        def tb_btn(icon, tip, on_click):
            return ft.IconButton(icon=icon, icon_size=15, tooltip=tip,
                                  on_click=on_click, width=44, height=44,
                                  style=ft.ButtonStyle(padding=0))
        controls = [
            ft.Row([
                tb_btn(ft.Icons.REFRESH, self.L("refresh"),
                       lambda e: self.render_sidebar("explorer")),
                tb_btn(ft.Icons.CREATE_NEW_FOLDER_OUTLINED, self.L("new_folder"),
                       self.new_folder),
                tb_btn(ft.Icons.NOTE_ADD_OUTLINED, self.L("new_file"),
                       self.new_file),
            ], spacing=6, height=32),
            ft.Divider(height=1, color=T("bg_divider")),
        ]
        root = self.ctx.workspace_root or ""
        controls.append(ft.Text(Path(root).name, size=12, color=T("text_dim"),
                                weight=ft.FontWeight.BOLD))
        tree_view = ft.ListView(expand=True, spacing=0, padding=0)
        self._tree_view = tree_view     # kept for incremental folder toggle
        self._fill_tree(tree_view, root, depth=0)
        controls.append(tree_view)
        return controls

    def _fill_tree(self, view: ft.ListView, path: str, depth: int) -> None:
        try:
            entries = self.ctx.tree.listdir(path)
        except Exception:
            return
        for ent in entries:
            # FIXED: this used `ent.icon`, but Entry has no `icon` attribute
            # (name/path/is_dir/size/mtime/children) — it crashed the whole
            # explorer sidebar at startup with "'Entry' object has no
            # attribute 'icon'". Icons come from lang_info() / folder glyph.
            if ent.is_dir:
                glyph, gcolor = "▤", "#e5c07b"
            else:
                info = lang_info(ent.path)
                glyph = info.get("icon", "≡")
                gcolor = info.get("color", "#bbb")
            # fixed-width icon cell + fixed indent so glyphs of different
            # widths can't make names collide or drift across depths
            row = ft.Row([
                ft.Container(width=16 * depth + 8),
                ft.Container(content=ft.Text(glyph, size=13, color=gcolor,
                                             selectable=False),
                             width=22, alignment=ft.Alignment(-1, 0)),
                ft.Text(ent.name, size=13, color=T("text_main"), expand=True,
                        no_wrap=True, max_lines=1),
            ], spacing=2, tight=True)
            if ent.is_dir:
                def toggle(e, p=ent.path):
                    # toggle WITHOUT rebuilding the whole side panel: the
                    # old path re-ran every sidebar builder for a one-folder
                    # change; only the tree ListView needs re-diffing
                    if p in self._expanded_dirs:
                        self._expanded_dirs.discard(p)
                    else:
                        self._expanded_dirs.add(p)
                    tree = getattr(self, "_tree_view", None)
                    if tree is None:
                        self.render_sidebar("explorer")
                        return
                    tree.controls.clear()
                    self._fill_tree(tree, self.ctx.workspace_root, 0)
                    try:
                        tree.update()
                    except Exception:
                        self.render_sidebar("explorer")
                row.on_click = toggle
                view.controls.append(
                    ft.Container(content=row, ink=True,
                                 padding=ft.Padding(0, 1, 0, 1)))
                if ent.path in self._expanded_dirs:
                    self._fill_tree(view, ent.path, depth + 1)
            else:
                def op(e, p=ent.path):
                    self.open_doc(p)
                row.on_click = op
                view.controls.append(
                    ft.Container(content=row, ink=True,
                                 padding=ft.Padding(0, 1, 0, 1)))
        try:
            view.update()
        except Exception:
            pass

    _expanded_dirs: set = set()

    def _safe_rel_name(self, name: str) -> Optional[str]:
        """Validate a user-typed file/folder name: strip whitespace/slashes,
        reject empty, hidden and path-traversal names ('..', 'a/../../b')."""
        name = (name or "").strip().strip("/").replace("\\", "/")
        parts = [p.strip() for p in name.split("/")]
        if not name or any(not p for p in parts):
            return None
        if any(p in (".", "..") for p in parts):
            return None
        return "/".join(parts)

    def _flash(self, msg: str) -> None:
        """Visible feedback on-device: statusbar text + a SnackBar toast.
        Silent failures are exactly what made 'file creation doesn't work'
        undiagnosable — every failure path now shows its reason."""
        self.set_status(msg)
        self.ctx.log(msg)
        try:
            # MD3 guideline: snackbars persist at least 4s (10s max) —
            # 2.5s dropped messages before slow readers could act on them
            self.page.overlay.append(
                ft.SnackBar(ft.Text(msg[:80]), duration=4000,
                            bgcolor=T("bg_side")))
            self.page.update()
        except Exception:
            pass

    # Plain-language remapping for the exceptions users actually hit
    # (NN/g: say what happened, why, and what to do — raw Errno strings
    # fail all three). Each entry: (what+why, what to do).
    _EXC_ADVICE = {
        PermissionError: ("the file or folder is read-only here",
                           "move the workspace to app storage or grant "
                           "All-files access in system settings"),
        FileNotFoundError: ("the file or folder was not found",
                            "refresh the explorer and retry"),
        IsADirectoryError: ("that path is a folder, not a file",
                            "pick a file name"),
        FileExistsError: ("something with that name already exists",
                           "choose a different name"),
        TimeoutError: ("the operation timed out",
                       "check the connection and try again"),
    }

    def _report_exc(self, where: str, exc: Exception) -> None:
        """Error UX: what / why / what-to-do in plain language, with the
        technical detail kept at the end for diagnosis."""
        advice = self._EXC_ADVICE.get(type(exc))
        if advice:
            what, todo = advice
            self._flash(f"{self.L('error')} ({where}): {what} — {todo} "
                        f"[{exc}]")
        else:
            self._flash(f"{self.L('error')} ({where}): "
                         "something went wrong — "
                         f"[{type(exc).__name__}: {exc}]")
        self.ctx.log(f"{where}: {type(exc).__name__}: {exc}")
        # EPERM on shared storage gets the guided fix (migrate / grant),
        # not just a message: this is the #1 on-device blocker.
        if isinstance(exc, PermissionError):
            from ..core.platform import is_scoped_storage
            if is_scoped_storage(self.ctx.workspace_root or ""):
                self.offer_workspace_migration(where)

    def new_file(self, e=None) -> None:
        async def go():
            try:
                name = await self.prompt(self.L("new_file"), "untitled.py")
                if not name:
                    self._flash(self.L("canceled"))
                    return
                rel = self._safe_rel_name(name)
                if not rel:
                    self._flash(f"{self.L('error')}: invalid name {name!r}")
                    return
                root = self.ctx.workspace_root
                abs_path = str(Path(root) / rel)
                self.ctx.tree.write(rel, b"")
                if not Path(abs_path).exists():  # belt & braces on-device
                    self._flash(f"{self.L('error')}: write failed for {rel}")
                    return
                self._flash(f"created {rel}")
                self.render_sidebar("explorer")
                self.open_doc(abs_path)
            except Exception as exc:
                self._report_exc("new_file", exc)
        self.page.run_task(go)

    def new_folder(self, e=None) -> None:
        async def go():
            try:
                name = await self.prompt(self.L("new_folder"), "folder")
                if not name:
                    self._flash(self.L("canceled"))
                    return
                rel = self._safe_rel_name(name)
                if not rel:
                    self._flash(f"{self.L('error')}: invalid name {name!r}")
                    return
                self.ctx.tree.mkdir(rel)
                if not (Path(self.ctx.workspace_root) / rel).is_dir():
                    self._flash(f"{self.L('error')}: mkdir failed for {rel}")
                    return
                self._flash(f"created {rel}/")
                self.render_sidebar("explorer")
            except Exception as exc:
                self._report_exc("new_folder", exc)
        self.page.run_task(go)

    def open_doc(self, path: str) -> None:
        """Open in native fallback view + remember as active tab."""
        if not self.ctx.docs:
            return
        doc = self.ctx.docs.open(path)
        self._active_tab = path
        if path not in self._open_tabs:
            self._open_tabs.append(path)
        self.native_text.value = doc.text()
        self._set_editor_visible(True)
        self._render_tabs()
        self.ctx.settings.remember_opened(path)

    def _set_editor_visible(self, editor_on: bool) -> None:
        """Show the native editor (or the empty-state placeholder)."""
        self.editor_container.visible = editor_on
        self.placeholder.visible = not editor_on
        for c in (self.editor_container, self.placeholder):
            try:
                c.update()
            except Exception:
                pass

    def _render_tabs(self) -> None:
        self.tabs_row.controls.clear()
        for path in self._open_tabs:
            name = path.rsplit("/", 1)[-1]
            info = lang_info(path)
            # VS Code convention: dirty (unsaved) tab shows a dot where
            # the close X sits; the X returns once saved
            doc = self.ctx.docs.docs.get(path) if self.ctx.docs else None
            dirty = bool(doc and doc.dirty)
            tab = ft.Container(
                content=ft.Row([
                    ft.Text(info["icon"], size=11, selectable=False,
                            color=info["color"]),
                    ft.Text(name, size=12, color=T("text_main")),
                    ft.IconButton(ft.Icons.CIRCLE, icon_size=8,
                                  visible=dirty, icon_color="#d7ba7d",
                                  width=44, height=44,
                                  style=ft.ButtonStyle(padding=0),
                                  on_click=lambda e, p=path: self.close_tab(p)),
                    ft.IconButton(ft.Icons.CLOSE, icon_size=12,
                                  visible=not dirty,
                                  width=44, height=44,
                                  style=ft.ButtonStyle(padding=0),
                                  on_click=lambda e, p=path: self.close_tab(p)),
                ], spacing=2, tight=True),
                bgcolor=T("bg_editor") if path == self._active_tab else "#2d2d2d",
                padding=ft.Padding(left=8, top=4, right=8, bottom=4), border_radius=4,
                on_click=lambda e, p=path: self.activate_tab(p),
                # Material tab convention: mark the active tab with an
                # accent bar UNDER the label, not a full border box
                border=ft.Border(
                    ft.BorderSide(0, "#00000000"), ft.BorderSide(0, "#00000000"),
                    ft.BorderSide(2, "#007acc"), ft.BorderSide(0, "#00000000"),
                ) if path == self._active_tab else None)
            self.tabs_row.controls.append(tab)
        if not self._open_tabs:
            self.tabs_row.controls.append(
                ft.Text(self.L("open_editor_full"), color=T("text_meta"), size=12))
        try:
            self.tabs_row.update()
        except Exception:
            pass

    def _refresh_tab_dirty(self) -> None:
        """Re-render tabs when dirty state flips (save/dirty change)."""
        self._render_tabs()

    def activate_tab(self, path: str) -> None:
        self.open_doc(path)

    def close_tab(self, path: str) -> None:
        if path in self._open_tabs:
            self._open_tabs.remove(path)
        if self.ctx.docs:
            self.ctx.docs.close(path)
        if self._active_tab == path:
            self._active_tab = self._open_tabs[0] if self._open_tabs else ""
            if self._active_tab:
                self.open_doc(self._active_tab)
            else:
                self.native_text.value = ""
                self._set_editor_visible(False)
        self._render_tabs()

    # ------------------------------------------------------------- git side
    def _side_git(self) -> list[ft.Control]:
        if not self.ctx.git or not self.ctx.git.is_repo():
            return [
                ft.Text("no git repository", size=12, color=T("text_meta")),
                ft.FilledButton("git init + first commit",
                                  on_click=self.git_init),
                ft.OutlinedButton(self.L("git_clone"),
                                  on_click=self.git_clone),
            ]
        state = self._git_state_cached or self.ctx.git.status().as_dict()
        self._git_state_cached = state
        controls = [
            ft.Row([
                ft.Text(f"⑂ {state['branch']}", size=12, color=T("text_dim")),
                ft.Container(expand=True),
                ft.IconButton(ft.Icons.REFRESH, icon_size=16,
                              on_click=lambda e: self.refresh_git()),
            ], height=30),
            ft.Row([
                ft.IconButton(ft.Icons.CLOUD_UPLOAD, icon_size=16,
                              tooltip=self.L("git_push"), on_click=self.git_push),
                ft.IconButton(ft.Icons.CLOUD_DOWNLOAD, icon_size=16,
                              tooltip=self.L("git_pull"), on_click=self.git_pull),
                ft.Container(expand=True),
                ft.TextButton(self.L("git_commit"), on_click=self.git_commit),
            ], height=30),
            ft.Text("Changes", size=11, color=T("text_dim")),
        ]
        for f in state["staged"] + state["unstaged"] + state["untracked"]:
            controls.append(self._git_row(f))
        if not (state["staged"] or state["unstaged"] or state["untracked"]):
            controls.append(ft.Text("  (clean)", size=12, color="#555"))
        return controls

    _git_state_cached: dict = {}

    def _git_row(self, f: dict) -> ft.Control:
        badge = {"M": ("M", "#e2c08d"), "A": ("A", "#7bc74d"),
                 "D": ("D", "#c94f6d"), "?": ("U", "#73c991")}.get(
            f["status"], ("·", "#888"))

        def gb(icon, fn):
            return ft.IconButton(icon=icon, icon_size=16, width=44, height=44,
                                  style=ft.ButtonStyle(padding=0),
                                  on_click=lambda e, p=f["path"]: fn([p]))
        return ft.Row([
            ft.Container(content=ft.Text(badge[0], size=11, color=T("bg_editor"),
                                         selectable=False),
                         bgcolor=badge[1], border_radius=3,
                         padding=ft.Padding(2,2,2,2)),
            ft.Text(f["path"], size=12, color=T("text_main"), expand=True, no_wrap=True),
            gb(ft.Icons.ADD, self.git_stage),
            gb(ft.Icons.REMOVE, self.git_unstage),
            gb(ft.Icons.UNDO, self.git_discard),
        ], spacing=2, tight=True)

    def refresh_git(self) -> None:
        # skeleton FIRST (blank panel reads as broken; skeletons read
        # as 'loading' and feel ~20-30% faster in perception studies)
        if self.side_view == "git":
            self._show_skeleton("git")
        def worker():
            try:
                state = self.ctx.git.status().as_dict()
                self._git_state_cached = state
                bus.publish(EV_GIT_STATE, state=state)
                self.render_sidebar("git")
            except Exception as exc:
                self.ctx.log(str(exc))
                if self.side_view == "git":
                    self.render_sidebar("git")   # drop skeletons on error too
        threading.Thread(target=worker, daemon=True).start()

    def git_init(self, e=None) -> None:
        def worker():
            if self.ctx.git is None:
                return
            self.ctx.git.init()
            (Path(self.ctx.workspace_root) / ".gitignore").write_text(
                "__pycache__/\n*.pyc\nnode_modules/\n.env\n", "utf-8")
            self.ctx.git.stage([".gitignore"])
            if self.ctx.git.is_repo():
                self.ctx.git.commit("initial commit")
            self.ctx.log("git initialized")
            self.render_sidebar("git")
        threading.Thread(target=worker, daemon=True).start()

    def git_stage(self, paths: list[str]) -> None:
        def worker():
            self.ctx.git.stage(paths)
            self.refresh_git()
        threading.Thread(target=worker, daemon=True).start()

    def git_unstage(self, paths: list[str]) -> None:
        def worker():
            self.ctx.git.unstage(paths)
            self.refresh_git()
        threading.Thread(target=worker, daemon=True).start()

    def git_discard(self, paths: list[str]) -> None:
        def worker():
            self.ctx.git.discard(paths)
            for p in paths:
                if self.ctx.docs:
                    self.ctx.docs.refresh_from_disk(
                        str(Path(self.ctx.workspace_root) / p))
            self.refresh_git()
        threading.Thread(target=worker, daemon=True).start()

    def git_commit(self, e=None) -> None:
        async def go():
            msg = await self.prompt(self.L("git_commit"), "update")
            if msg is None:
                return
            def worker():
                try:
                    out = self.ctx.git.commit(msg)
                    self.ctx.log(out or "committed")
                except Exception as exc:
                    self.ctx.log(f"commit: {exc}")
                self.refresh_git()
            threading.Thread(target=worker, daemon=True).start()
        self.page.run_task(go)

    def git_push(self, e=None) -> None:
        def worker():
            tok = self.ctx.settings.get("github.pat", "")
            try:
                out = self.ctx.git.push(token=tok)
                self.ctx.log(out or "pushed")
            except Exception as exc:
                self.ctx.log(f"push: {exc}")
        threading.Thread(target=worker, daemon=True).start()

    def git_pull(self, e=None) -> None:
        def worker():
            tok = self.ctx.settings.get("github.pat", "")
            try:
                out = self.ctx.git.pull(token=tok)
                self.ctx.log(out or "pulled")
            except Exception as exc:
                self.ctx.log(f"pull: {exc}")
        threading.Thread(target=worker, daemon=True).start()

    def git_clone(self, e=None) -> None:
        async def go():
            url = await self.prompt(self.L("git_clone"),
                                    "https://github.com/user/repo.git")
            if not url:
                return
            def worker():
                try:
                    tok = self.ctx.settings.get("github.pat", "")
                    dest = str(Path(default_workspace_root()) /
                               url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git"))
                    self.ctx.git.clone(url, dest, token=tok)
                    self.ctx.open_workspace(dest)
                    self.render_sidebar("explorer")
                    self.ctx.log(f"cloned -> {dest}")
                except Exception as exc:
                    self.ctx.log(f"clone: {exc}")
            threading.Thread(target=worker, daemon=True).start()
        self.page.run_task(go)

    # -------------------------------------------------------- remote panel
    def _side_remote(self) -> list[ft.Control]:
        controls = []
        hosts = self.ctx.settings.get("remote_hosts", []) or []
        controls.append(ft.Text(self.L("activity_remote"), size=11,
                                color=T("text_dim")))
        for h in hosts:
            connected = self.ctx.remote_name == h.get("name")
            controls.append(ft.Container(
                content=ft.Row([
                    ft.Icon(ft.Icons.DNS_OUTLINED if not connected
                            else ft.Icons.DNS, size=16,
                            color="#7bc74d" if connected else "#888"),
                    ft.Text(f"{h.get('user','')}@{h.get('host','')}",
                            size=12, color=T("text_main"), expand=True),
                    ft.IconButton(ft.Icons.CLOSE, icon_size=16,
                                  width=44, height=44,
                                  style=ft.ButtonStyle(padding=0),
                                  on_click=lambda e, n=h.get("name"):
                                  self.remote_remove(n)),
                ], tight=True),
                on_click=lambda e, p=dict(h): self.remote_connect(p),
                ink=True))
        if self.ctx.remote:
            controls.append(ft.Text(
                f"root: {self.ctx.remote.remote_root}", size=11, color=T("text_dim")))
            controls.append(ft.Text(
                "workspace is REMOTE — explorer, open, save & run now "
                "operate over SSH/SFTP", size=11, color="#7bc74d"))
            # remote command box: run any command on the host, output goes
            # to the terminal panel (auto-opens)
            self.remote_cmd = ft.TextField(
                hint_text="ssh: ls -la", dense=True,
                on_submit=self.remote_run_command, expand=True)
            controls.append(ft.Row([
                self.remote_cmd,
                ft.IconButton(ft.Icons.PLAY_ARROW, icon_size=16,
                              on_click=self.remote_run_command,
                              tooltip="run on host"),
                ft.IconButton(ft.Icons.TERMINAL, icon_size=16,
                              on_click=lambda e: self.remote_open_shell(),
                              tooltip="open shell"),
            ], spacing=4))
            controls.append(ft.Row([
                ft.FilledButton(self.L("activity_explorer") + " →",
                                height=34,
                                on_click=lambda e: self.remote_show_explorer()),
                ft.OutlinedButton(self.L("disconnect"),
                                  on_click=lambda e: self.remote_disconnect()),
            ], spacing=4))
        if not hosts:
            controls.extend(self._empty_state(
                ft.Icons.DNS_OUTLINED,
                "No SSH hosts yet — connect to edit remote files",
                "+ " + self.L("connect"), self.remote_add))
            return controls
        controls.append(ft.OutlinedButton("+ " + self.L("connect"),
                                          on_click=self.remote_add))
        return controls

    def remote_run_command(self, e=None) -> None:
        """Run the typed command on the SSH host; output to terminal."""
        if not self.ctx.remote:
            return
        cmd = (getattr(self, "remote_cmd", None) and
               self.remote_cmd.value or "").strip()
        if not cmd:
            return
        self.open_bottom("terminal")
        def worker():
            try:
                res = self.ctx.remote.run(cmd, timeout=120)
                self.ctx.log(f"$ ssh: {cmd}")
                for ln in ((res.get("out") or "") + (res.get("err") or "")
                           ).splitlines():
                    self.ctx.log(ln)
                self.ctx.log(f"exit {res.get('code')}")
            except Exception as exc:
                self._flash(f"{self.L('error')}: remote: {exc}")
        threading.Thread(target=worker, daemon=True).start()

    def remote_open_shell(self, e=None) -> None:
        """Feed the terminal panel with a live-ish remote shell: commands
        typed in the terminal input run over SSH (one-shot per line)."""
        if not self.ctx.remote:
            return
        self.open_bottom("terminal")
        self.ctx.log(f"ssh shell: {self.ctx.remote_name} "
                     f"(commands run on host, one per line)")
        self._term_target = "remote"

    def remote_show_explorer(self) -> None:
        """Point the explorer at the remote root (SFTP tree already
        active after connect) — the real 'browse remote files' step."""
        if not self.ctx.remote:
            return
        if self._phone():
            self.close_side_sheet()
        self.render_sidebar("explorer")
        self.set_status(f"remote explorer: {self.ctx.remote.remote_root}")

    def remote_add(self, e=None) -> None:
        async def go():
            host = await self.prompt("SSH host", "192.168.1.10")
            if not host:
                return
            user = await self.prompt("SSH user", "root")
            pwd = await self.prompt("SSH password", "")
            root = await self.prompt("Remote root", f"/home/{user}/projects")
            profile = {"name": f"{user}@{host}", "host": host,
                       "port": 22, "user": user,
                       "auth": {"password": pwd}, "root": root}
            self.ctx.settings.upsert_remote_host(profile)
            self.remote_connect(profile)
        self.page.run_task(go)

    def remote_connect(self, profile: dict) -> None:
        def worker():
            try:
                self.ctx.open_remote(profile)
                self.ctx.log("remote connected — workspace is now remote "
                             "(SFTP browse/edit/save, ssh run)")
                self.render_sidebar("remote")
                self.render_sidebar("explorer")
                self._flash(f"connected {self.ctx.remote_name} — "
                            "explorer shows remote files")
            except Exception as exc:
                self._flash(f"{self.L('error')}: connect failed: {exc}")
                self.ctx.log(f"remote connect: {exc}")
        threading.Thread(target=worker, daemon=True).start()

    def remote_disconnect(self) -> None:
        try:
            self.ctx.close_remote()
        except Exception as exc:
            self.ctx.log(f"remote close: {exc}")
        self._term_target = "local"
        self.render_sidebar("remote")
        self.render_sidebar("explorer")
        self._flash("back to local workspace")

    def remote_remove(self, name: str) -> None:
        self.ctx.settings.del_remote_host(name)
        self.render_sidebar("remote")

    # ---------------------------------------------------- extensions panel
    def _side_extensions(self) -> list[ft.Control]:
        self.ext_query = ft.TextField(hint_text=self.L("search_marketplace"),
                                      dense=True, on_submit=self.ext_search)
        controls = [
            ft.Row([self.ext_query,
                    ft.IconButton(ft.Icons.SEARCH, on_click=self.ext_search)],
                   spacing=4),
            ft.Text("Installed", size=11, color=T("text_dim")),
        ]
        installed = self.ctx.extensions.list_installed()
        if not installed:
            controls.extend(self._empty_state(
                ft.Icons.EXTENSION,
                "No extensions installed — search the marketplace above"))
        for ext in installed:
            controls.append(ft.Row([
                ft.Text(ext["label"], size=12, color=T("text_main"), expand=True,
                        no_wrap=True),
                ft.Text(ext["version"], size=11, color=T("text_meta")),
                ft.IconButton(ft.Icons.DELETE_OUTLINE, icon_size=16,
                              width=44, height=44,
                              style=ft.ButtonStyle(padding=0),
                              on_click=lambda e, i=ext["id"]:
                              self.ext_uninstall(i)),
            ], tight=True))
        if self._ext_results:
            controls.append(ft.Text("Marketplace results", size=11,
                                    color=T("text_dim")))
            for r in self._ext_results[:20]:
                controls.append(ft.Container(
                    content=ft.Column([
                        ft.Row([
                            ft.Text(r["label"] or r["id"], size=12,
                                    color="#eee", expand=True, no_wrap=True),
                            ft.Text(f"⇩{r.get('downloadCount', 0):,}",
                                    size=11, color=T("text_meta")),
                        ], tight=True),
                        ft.Text(r.get("description", ""), size=11, color=T("text_meta"),
                                max_lines=2),
                        ft.Row([
                            ft.FilledButton(self.L("install"), height=26,
                                           on_click=lambda e, i=r["id"]:
                                           self.ext_install(i)),
                        ], tight=True),
                    ], spacing=2),
                    bgcolor=T("bg_tab"), padding=6, border_radius=6))
        return controls

    _ext_results: list = []

    def ext_search(self, e=None) -> None:
        q = (getattr(self, "ext_query", None) and self.ext_query.value) or ""
        if not q.strip():
            return
        def worker():
            try:
                self._ext_results = self.ctx.extensions.search(q)
                if not self._ext_results:
                    self._flash("no extensions matched — try a shorter query")
            except Exception as exc:
                # distinguish network failure from 'no results' so the user
                # knows WHICH problem they have
                self._flash(f"{self.L('error')}: marketplace unreachable "
                            f"({exc.__class__.__name__})")
            self.render_sidebar("extensions")
        threading.Thread(target=worker, daemon=True).start()

    def ext_install(self, ext_id: str) -> None:
        def worker():
            try:
                self.ctx.log(self.L("downloading", name=ext_id))
                ext = self.ctx.extensions.install(ext_id)
                if ext:
                    self._flash(f"installed {ext_id}")
                    self.ctx.publish_event({"type": "theme"})
                else:
                    self._flash(f"{self.L('error')}: install failed "
                                f"(download error) {ext_id}")
            except Exception as exc:
                self._flash(f"{self.L('error')}: "
                            f"{exc.__class__.__name__}: {exc}")
            self.render_sidebar("extensions")
        threading.Thread(target=worker, daemon=True).start()

    def ext_uninstall(self, ext_id: str) -> None:
        self.ctx.extensions.uninstall(ext_id)
        self.render_sidebar("extensions")

    # -------------------------------------------------------- runtimes side
    def _side_runtimes(self) -> list[ft.Control]:
        controls = [ft.Text(self.L("activity_run"), size=11, color=T("text_dim"))]
        for r in self.ctx.runtimes.status():
            controls.append(ft.Container(
                content=ft.Row([
                    ft.Container(content=ft.Text(
                        "✔" if r["installed"] else "○", size=11,
                        color="#7bc74d" if r["installed"] else "#777",
                        selectable=False), width=18),
                    ft.Column([
                        ft.Text(r["name"], size=12, color=T("text_main"), no_wrap=True),
                        ft.Text(r["version"] or "not installed", size=11,
                                color=T("text_meta")),
                    ], spacing=0, expand=True),
                    ft.IconButton(ft.Icons.DOWNLOAD, icon_size=14,
                                  visible=not r["installed"],
                                  on_click=lambda e, i=r["id"]:
                                  self._maybe_install(
                                      i, self.L("runtime_install_prompt",
                                                name=r["name"]))),
                ], spacing=6, tight=True),
                bgcolor=T("bg_tab"), padding=6, border_radius=6))
        return controls

    # ---------------------------------------------------------- search side
    def _side_search(self) -> list[ft.Control]:
        self.search_field = ft.TextField(hint_text="grep…", dense=True,
                                         on_submit=self._do_search)
        return [
            ft.Row([self.search_field,
                    ft.IconButton(ft.Icons.SEARCH, on_click=self._do_search)]),
            ft.Container(content=self._search_results, expand=True),
        ]

    _search_results: ft.ListView = ft.ListView(expand=True, spacing=2)

    def _do_search(self, e=None) -> None:
        q = self.search_field.value or ""
        if not q or not self.ctx.tree:
            return
        def worker():
            view = ft.ListView(expand=True, spacing=2)
            found = 0
            for fp in self.ctx.tree.walk():
                try:
                    if q.lower() in self.ctx.tree.read(fp).decode(
                            "utf-8", "replace").lower():
                        view.controls.append(
                            ft.Text(fp, size=11, color="#73c991"))
                        found += 1
                        if found > 200:
                            break
                except Exception:
                    continue
            view.controls.append(ft.Text(f"{found} matches", size=11,
                                         color=T("text_meta")))
            self._search_results = view
            self.render_sidebar("search")
        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------- settings
    def open_settings(self, e=None) -> None:
        s = self.ctx.settings

        def group(title: str) -> ft.Text:
            return ft.Text(title, size=11, weight=ft.FontWeight.BOLD,
                           color=T("text_dim"))

        lang_dd = ft.Dropdown(value=s.get("ui_language", "en"),
                              options=[ft.dropdown.Option(o) for o in
                                        ("en", "fa", "both")],
                              label=self.L("language"), dense=True)
        theme_dd = ft.Dropdown(value=s.get("theme_mode", "dark"),
                               options=[ft.dropdown.Option(o) for o in
                                        ("dark", "light")],
                               label=self.L("theme"), dense=True)
        font_sz = ft.Slider(min=10, max=22, divisions=12,
                            value=s.get("font_size", 14),
                            label="{value}")
        pat = ft.TextField(value=s.get("github.pat", ""), password=True,
                           can_reveal_password=True, label="GitHub PAT")
        git_user = ft.TextField(value=s.get("git.username", ""),
                                label="git user.name")
        git_email = ft.TextField(value=s.get("git.email", ""),
                                 label="git user.email")
        # editor prefs consumed by the Monaco page (meta -> options)
        minimap_sw = ft.Switch(value=s.get("editor_minimap", True),
                               label="minimap")
        wrap_sw = ft.Switch(value=s.get("editor_wordwrap", False),
                            label="word wrap")

        def save(e=None):
            s.set("ui_language", lang_dd.value)
            s.set("theme_mode", theme_dd.value)
            s.set("font_size", int(font_sz.value or 14))
            s.set("github.pat", pat.value.strip())
            s.set("git.username", git_user.value.strip())
            s.set("git.email", git_email.value.strip())
            s.set("editor_minimap", bool(minimap_sw.value))
            s.set("editor_wordwrap", bool(wrap_sw.value))
            self.page.rtl = s.get("ui_language") == "fa"
            # THEME FIX: switch the token palette FIRST so rebuilds below
            # resolve light/dark colors, flip flet's own chrome, then
            # re-skin every themed control — no app reload needed.
            set_theme_mode(s.get("theme_mode", "dark"))
            self.page.theme_mode = (ft.ThemeMode.DARK if
                                   s.get("theme_mode") != "light"
                                   else ft.ThemeMode.LIGHT)
            self.apply_theme()
            self.ctx.publish_event({"type": "theme",
                                    "dark": s.get("theme_mode") != "light"})
            self.set_status(self.L("settings_saved"))
            self.page.pop_dialog()

        dlg = ft.AlertDialog(
            title=ft.Text(self.L("activity_settings")),
            # grouped settings (research: flat grouped sections beat one
            # undifferentiated 6-control stack; captions over bare labels)
            content=ft.Column([
                group("General"),
                ft.Row([lang_dd], spacing=6),
                ft.Row([theme_dd, ft.Container(
                    content=ft.Column([ft.Text("minimap", size=12,
                                               color=T("text_main")),
                                       minimap_sw], spacing=0, tight=True))],
                       spacing=8),
                group("Editor"),
                font_sz,
                ft.Row([ft.Container(
                    content=ft.Column([ft.Text("word wrap", size=12,
                                               color=T("text_main")),
                                       wrap_sw], spacing=0, tight=True))]),
                group("Git"),
                git_user, git_email, pat,
            ], tight=True, scroll=ft.ScrollMode.AUTO, spacing=8),
            actions=[ft.TextButton(self.L("save"), on_click=save),
                     ft.TextButton(self.L("cancel"),
                                   on_click=lambda e: self.page.pop_dialog())],
        )
        self.page.show_dialog(dlg)

    # ------------------------------------------------------------ data panel
    def _side_data(self) -> list[ft.Control]:
        """Data tools: CSV/Excel viewer, databases, REST client, TODOs.
        Native replacements for Rainbow CSV / Excel Viewer / SQLTools /
        REST Client / Todo Tree extensions."""
        controls: list[ft.Control] = [
            ft.Text(self.L("activity_data"), size=11, color=T("text_dim")),
            ft.Row([
                ft.FilledButton("CSV", height=30,
                                on_click=lambda e: self.pick_data_file(".csv")),
                ft.FilledButton("Excel", height=30,
                                on_click=lambda e: self.pick_data_file(".xlsx")),
                ft.FilledButton(self.L("db_connect"), height=30,
                                on_click=self.db_connect_prompt),
            ], spacing=4),
            ft.Row([
                ft.OutlinedButton(self.L("scan_todos"), height=28,
                                 on_click=self.scan_todos),
                ft.OutlinedButton(self.L("rest_client"), height=28,
                                  on_click=self.show_rest_client),
            ], spacing=4),
            ft.Divider(height=1),
        ]
        # current CSV table view (if any)
        if self._csv_view_path:
            controls.extend(self._csv_view())
        # saved db connections
        controls.append(ft.Text(self.L("db_connections"), size=11,
                                color=T("text_dim")))
        for p in self.ctx.databases.saved_profiles():
            connected = p.get("name") in self.ctx.databases.connections
            controls.append(ft.Container(
                content=ft.Row([
                    ft.Icon(ft.Icons.DATA_OBJECT if not connected else ft.Icons.DATA_OBJECT, size=16,
                            color="#7bc74d" if connected else "#888"),
                    ft.Text(f"{p.get('name')} ({p.get('type','sqlite')})",
                            size=12, color=T("text_main"), expand=True),
                    ft.IconButton(ft.Icons.CLOSE, icon_size=16,
                                  width=44, height=44,
                                  style=ft.ButtonStyle(padding=0),
                                  on_click=lambda e, n=p.get("name"):
                                  self.db_remove(n)),
                ], tight=True),
                on_click=lambda e, pr=dict(p): self.db_open(pr), ink=True))
        if self._db_view:
            controls.extend(self._db_view)
        if self._todo_results:
            controls.append(ft.Divider(height=1))
            controls.append(ft.Text(self.L("todos_panel"), size=11,
                                    color=T("text_dim")))
            controls.extend(self._todo_results[:15])
        return controls

    _csv_view_path: str = ""
    _csv_table: list = []
    _db_view: list = []
    _todo_results: list = []

    def pick_data_file(self, suffix: str) -> None:
        """Open a CSV (native) or Excel (needs openpyxl) file into the view."""
        if not self.ctx.tree:
            return
        async def go():
            path = await self.ctx.pick_data_file(suffix)
            if path:
                self._load_data_view(path)
        self.page.run_task(go)

    def _load_data_view(self, path: str) -> None:
        from ..integrations import datatools
        if path.lower().endswith((".csv", ".tsv")):
            def worker():
                try:
                    data = datatools.load_csv(path, page=0, page_size=50)
                    self._csv_view_path = path
                    self._csv_table = data
                except Exception as exc:
                    self.ctx.log(f"csv: {exc}")
                self.render_sidebar("data")
            threading.Thread(target=worker, daemon=True).start()
        elif path.lower().endswith((".xlsx", ".xls")):
            if not datatools.openpyxl_available():
                self.ctx.log(self.L("db_driver_missing",
                                    cmd=datatools.openpyxl_install_command()))
                return
            def worker():
                try:
                    sheets = datatools.list_sheets(path)
                    data = datatools.load_sheet(path, sheets[0] if sheets else None)
                    self._csv_view_path = path
                    self._csv_table = data
                    data["sheet"] = sheets[0] if sheets else ""
                except Exception as exc:
                    self.ctx.log(f"xlsx: {exc}")
                self.render_sidebar("data")
            threading.Thread(target=worker, daemon=True).start()

    def _csv_view(self) -> list[ft.Control]:
        data = self._csv_table
        if not data or not data.get("columns"):
            return [ft.Text("(no data)", size=11, color=T("text_meta"))]
        name = self._csv_view_path.rsplit("/", 1)[-1]
        cols: list[ft.Control] = [
            ft.Text(f"{name} · {data.get('total', 0)} rows · "
                    f"delim {data.get('delimiter', ',')}", size=11, color=T("text_meta")),
            ft.Text(self.L("edit_cell"), size=11, color=T("text_meta")),
        ]
        rows = data.get("rows", [])[:12]  # mobile: preview page
        for i, row in enumerate(rows):
            cells = []
            for j, cell in enumerate(row[:6]):
                cells.append(ft.Container(
                    content=ft.Text(str(cell), size=11, color=T("text_main"),
                                     no_wrap=True),
                    bgcolor=T("bg_tab"), padding=ft.Padding(4, 2, 4, 2),
                    border_radius=3, ink=True,
                    on_click=lambda e, ri=i, cj=j: self._edit_csv_cell(ri, cj)))
            cols.append(ft.Row(cells, spacing=3, scroll=ft.ScrollMode.AUTO))
        return cols

    def _edit_csv_cell(self, ri: int, cj: int) -> None:
        from ..integrations import datatools
        current = ""
        try:
            current = str(self._csv_table["rows"][ri][cj])
        except Exception:
            pass
        async def go():
            new = await self.prompt("cell", current)
            if new is None:
                return
            def worker():
                try:
                    datatools.update_csv_cell(self._csv_view_path, ri, cj, new)
                    self._load_data_view(self._csv_view_path)
                except Exception as exc:
                    self.ctx.log(f"csv edit: {exc}")
            threading.Thread(target=worker, daemon=True).start()
        self.page.run_task(go)

    # ----------------------------------------------------------------- databases
    def db_connect_prompt(self, e=None) -> None:
        async def go():
            dtype = await self.prompt("type (sqlite/mysql/postgres/mongodb/redis)",
                                       "sqlite")
            if not dtype:
                return
            profile = {"name": f"{dtype}-1", "type": dtype}
            if dtype == "sqlite":
                path = await self.prompt("db file path", "")
                profile["path"] = path or ""
            else:
                profile["host"] = (await self.prompt("host", "127.0.0.1")) or ""
                profile["port"] = int((await self.prompt("port", "")) or 0)
                profile["user"] = (await self.prompt("user", "")) or ""
                profile["password"] = (await self.prompt("password", "")) or ""
                profile["database"] = (await self.prompt("database", "")) or ""
            self.db_open(profile)
        self.page.run_task(go)

    def db_open(self, profile: dict) -> None:
        def worker():
            try:
                conn = self.ctx.databases.open(profile)
                self.ctx.databases.upsert_profile(profile)
                tables = conn.list_tables()
                self._db_view = [
                    ft.Text(f"✔ {profile['name']}: {len(tables)} tables",
                            size=11, color="#7bc74d")]
                for t in tables[:20]:
                    self._db_view.append(ft.Container(
                        content=ft.Row([
                            ft.Icon(ft.Icons.TABLE_CHART, size=14,
                                    color=T("text_meta")),
                            ft.Text(t["name"], size=12, color=T("text_main"),
                                    expand=True),
                        ], tight=True),
                        on_click=lambda e, n=t["name"]: self.db_browse(
                            profile["name"], n),
                        ink=True))
            except Exception as exc:
                self.ctx.log(f"db: {exc}")
                self._db_view = [ft.Text(str(exc)[:120], size=11, color="#c94f6d")]
            self.render_sidebar("data")
        threading.Thread(target=worker, daemon=True).start()

    def db_browse(self, name: str, table: str) -> None:
        def worker():
            conn = self.ctx.databases.connections.get(name)
            if not conn:
                return
            try:
                page = conn.select_page(table, page=0, page_size=20)
                self._db_view.append(ft.Divider(height=1))
                self._db_view.append(
                    ft.Text(f"{table} · {page['total']} rows", size=11,
                            color=T("text_dim")))
                header = ft.Row([ft.Text(c, size=11, color="#569cd6",
                                         no_wrap=True) for c in page["columns"][:6]],
                                spacing=4, scroll=ft.ScrollMode.AUTO)
                self._db_view.append(header)
                for row in page["rows"][:12]:
                    self._db_view.append(ft.Row(
                        [ft.Text("" if c is None else str(c), size=11,
                                 color=T("text_main"), no_wrap=True)
                         for c in row[:6]], spacing=4,
                        scroll=ft.ScrollMode.AUTO))
            except Exception as exc:
                self.ctx.log(f"db browse: {exc}")
            self.render_sidebar("data")
        threading.Thread(target=worker, daemon=True).start()

    def db_remove(self, name: str) -> None:
        self.ctx.databases.close(name)
        self.ctx.databases.remove_profile(name)
        self.render_sidebar("data")

    # -------------------------------------------------------------------- TODOs
    def scan_todos(self, e=None) -> None:
        from ..integrations import datatools
        if not self.ctx.tree:
            return
        def worker():
            items = datatools.scan_workspace(self.ctx.tree)
            stats = datatools.todo_stats(items)
            self._todo_results = [
                ft.Text(f"{stats['items']} items in {stats['files']} files · "
                        + " ".join(f"{k}:{v}" for k, v in stats["byTag"].items()),
                        size=11, color="#e2c08d")]
            for fp, found in items.items():
                self._todo_results.append(ft.Container(
                    content=ft.Column([
                        ft.Text(fp.rsplit("/", 1)[-1], size=11, color="#73c991"),
                        *[ft.Text(f"{it['tag']} L{it['line']}: {it['text']}",
                                  size=11, color="#999") for it in found[:5]],
                    ], spacing=1),
                    on_click=lambda e, p=fp: self.open_doc(p), ink=True))
            self.render_sidebar("data")
        threading.Thread(target=worker, daemon=True).start()

    # -------------------------------------------------------------- REST client
    def show_rest_client(self, e=None) -> None:
        method = ft.Dropdown(value="GET", dense=True, height=40,
                             options=[ft.dropdown.Option(m) for m in
                                      ("GET", "POST", "PUT", "PATCH", "DELETE")])
        url = ft.TextField(hint_text="https://api…", dense=True)
        headers = ft.TextField(hint_text="Authorization: Bearer …", dense=True,
                               multiline=True, min_lines=1, max_lines=3)
        body = ft.TextField(hint_text='{"json": true}', dense=True, multiline=True,
                            min_lines=1, max_lines=4)
        result = ft.Text("", size=11, color=T("text_main"), selectable=True)

        def send(ev=None):
            from ..integrations import datatools
            def worker():
                res = datatools.http_request(method.value, url.value or "",
                                             headers.value or "", body.value or "")
                if not res.get("ok"):
                    result.value = f"✗ {res.get('error', '')[:200]}"
                else:
                    result.value = (f"{res['status']} {res['reason']} · "
                                    f"{res['elapsed_ms']}ms · "
                                    f"{res.get('size', 0)}B\n"
                                    f"{res.get('body', '')[:500]}")
                self.ctx.log(f"REST {method.value} {url.value} -> "
                             f"{res.get('status', res.get('error', ''))}")
                try:
                    result.update()
                except Exception:
                    pass
            threading.Thread(target=worker, daemon=True).start()

        url.on_submit = send
        dlg = ft.AlertDialog(
            title=ft.Text(self.L("rest_client")),
            content=ft.Column([method, url, headers, body, result], tight=True,
                              spacing=6, scroll=ft.ScrollMode.AUTO),
            actions=[ft.TextButton(self.L("send_request"), on_click=send),
                     ft.TextButton(self.L("close_tab"),
                                   on_click=lambda e: self.page.pop_dialog())])
        self.page.show_dialog(dlg)

    # ---------------------------------------------------------- server control
    def _side_server(self) -> list[ft.Control]:
        controls: list[ft.Control] = [
            ft.Text(self.L("activity_server"), size=11, color=T("text_dim"))]
        if not self.ctx.serverctl:
            controls.append(ft.Text(self.L("no_remote"), size=11, color="#c94f6d"))
            controls.append(ft.OutlinedButton(self.L("activity_remote"),
                             on_click=lambda e: self.render_sidebar("remote")))
            return controls
        controls.append(ft.OutlinedButton(self.L("server_snapshot"),
                         on_click=self.srv_refresh))
        if self._srv_view:
            controls.extend(self._srv_view)
        controls.append(ft.OutlinedButton(self.L("docker_panel"),
                         on_click=self.srv_docker))
        return controls

    _srv_view: list = []

    def srv_refresh(self, e=None) -> None:
        if not self.ctx.serverctl:
            return
        def worker():
            try:
                snap = self.ctx.serverctl.snapshot()
                self._srv_view = [
                    ft.Text(f"{snap.get('HOSTNAME', snap.get('host',''))}",
                            size=12, color=T("text_main"), weight=ft.FontWeight.BOLD),
                    ft.Text(snap.get("KERNEL", ""), size=11, color=T("text_meta")),
                    ft.Text(f"up: {snap.get('UPTIME','')}", size=11, color=T("text_main")),
                    ft.Text(f"load: {snap.get('LOAD','')}", size=11, color=T("text_main")),
                    ft.Text(f"mem: {snap.get('MEM','')}", size=11, color=T("text_main")),
                    ft.Text(f"disk: {snap.get('DISK','')}", size=11, color=T("text_main")),
                    ft.Divider(height=1),
                    ft.Text(self.L("service_ctl"), size=11, color=T("text_dim")),
                ]
                for svc in (self.ctx.serverctl.list_services() or [])[:10]:
                    row = ft.Container(content=ft.Row([
                        ft.Text(svc["service"], size=11, color=T("text_main"), expand=True),
                        ft.IconButton(ft.Icons.PLAY_ARROW, icon_size=14,
                                      on_click=lambda e, s=svc["service"]:
                                      self.srv_service(s, "start")),
                        ft.IconButton(ft.Icons.PAUSE, icon_size=14,
                                      on_click=lambda e, s=svc["service"]:
                                      self.srv_service(s, "stop")),
                        ft.IconButton(ft.Icons.REFRESH, icon_size=14,
                                      on_click=lambda e, s=svc["service"]:
                                      self.srv_service(s, "restart")),
                    ], tight=True), ink=True)
                    self._srv_view.append(row)
            except Exception as exc:
                self.ctx.log(f"server: {exc}")
            self.render_sidebar("server")
        threading.Thread(target=worker, daemon=True).start()

    def srv_service(self, service: str, action: str) -> None:
        def worker():
            res = self.ctx.serverctl.service_action(service, action)
            self.ctx.log(f"systemctl {action} {service}: "
                         f"{res.get('output','')[:120]}")
        threading.Thread(target=worker, daemon=True).start()

    def srv_docker(self, e=None) -> None:
        if not self.ctx.serverctl:
            return
        def worker():
            containers = self.ctx.serverctl.docker_ps()
            lines = [ft.Text(f"{c['name']}: {c['status']} ({c['image']})",
                            size=11, color=T("text_main"), selectable=True)
                     for c in containers[:15]]
            if not lines:
                lines = [ft.Text("(no containers or no docker)", size=11,
                                 color=T("text_meta"))]
            self._srv_view.extend([ft.Divider(height=1),
                                   ft.Text(self.L("docker_panel"), size=11,
                                           color=T("text_dim")), *lines])
            self.render_sidebar("server")
        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------ myket panel
    def _side_myket(self) -> list[ft.Control]:
        controls: list[ft.Control] = [
            ft.Text(self.L("activity_myket"), size=11, color=T("text_dim")),
            ft.FilledButton(self.L("myket_update"), icon=ft.Icons.SYSTEM_UPDATE,
                             on_click=lambda e: self._myket_call("check_for_update")),
            ft.FilledButton(self.L("myket_rate"), icon=ft.Icons.STAR,
                            on_click=lambda e: self._myket_call("open_rating")),
            ft.OutlinedButton(self.L("myket_open"), icon=ft.Icons.INFO,
                              on_click=lambda e: self._myket_call("open_app_page")),
            ft.OutlinedButton(self.L("myket_dev"), icon=ft.Icons.APPS,
                              on_click=lambda e: self._myket_call("show_developer_apps")),
            ft.Text(self.L("myket_iab_note"), size=11, color=T("text_meta")),
        ]
        return controls

    def _myket_call(self, fn: str) -> None:
        async def go():
            from ..integrations import myket
            ok = await getattr(myket, fn)(self.page)
            if not ok:
                self.ctx.log("couldn't open Myket — is it installed?")
        self.page.run_task(go)


def build_app(ctx: AppContext) -> TakUI:
    return TakUI(ctx)
