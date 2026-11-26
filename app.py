"""FUNBOX 表情备注助手 —— Windows 桌面界面。"""

from __future__ import annotations

import ctypes
import os
import queue
import re
import sys
import threading
import traceback
import uuid
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageOps, ImageTk

import app_config
import funbox_core
import vision

try:
    import pystray
except ImportError:
    pystray = None

APP_TITLE = "FUNBOX 表情备注助手"
APP_VERSION = "1.0.3"

BG = "#242628"
PANEL = "#2d3033"
PANEL_2 = "#383c40"
FIELD = "#1e2022"
TEXT = "#e8e6e3"
MUTED = "#9ba1a6"
BORDER = "#3a3f44"
ACCENT = "#6fcf97"
ACCENT_DK = "#3f8f63"
ORANGE = "#d98a52"
ORANGE_DK = "#a9683d"
RED = "#e06c75"
YELLOW = "#e8c07d"

FONT = ("Microsoft YaHei UI", 10)
FONT_BOLD = ("Microsoft YaHei UI", 10, "bold")
FONT_SMALL = ("Microsoft YaHei UI", 9)
FONT_TITLE = ("Microsoft YaHei UI", 15, "bold")
FONT_MONO = ("Consolas", 9)

UI_SCALE = 1.0


def enable_high_dpi() -> float:
    """启用系统级 DPI 感知，返回相对 96 DPI 的缩放比。"""
    if sys.platform != "win32":
        return 1.0
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    try:
        dpi = int(ctypes.windll.user32.GetDpiForSystem())
    except Exception:
        dpi = 96
    if dpi <= 0:
        dpi = 96
    return dpi / 96.0


def px(value: float) -> int:
    return max(1, round(value * UI_SCALE))


def resource_path(relative: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / relative


def _flatten(image: Image.Image, background=(35, 37, 39)) -> Image.Image:
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        canvas = Image.new("RGB", rgba.size, background)
        canvas.paste(rgba, mask=rgba.getchannel("A"))
        return canvas
    return image.convert("RGB")


def make_thumbnail(path: Path, size: int) -> Image.Image:
    with Image.open(path) as image:
        image.seek(0)
        image = ImageOps.exif_transpose(image)
        rgb = _flatten(image)
        rgb.thumbnail((size, size), Image.LANCZOS)
        canvas = Image.new("RGB", (size, size), (31, 33, 35))
        canvas.paste(rgb, ((size - rgb.width) // 2, (size - rgb.height) // 2))
        return canvas


def load_preview(path: Path, max_width: int, max_height: int):
    with Image.open(path) as image:
        image_format = (image.format or "?").upper()
        try:
            frame_count = int(getattr(image, "n_frames", 1))
        except Exception:
            frame_count = 1
        size = image.size
        image.seek(0)
        if frame_count <= 1:
            image = ImageOps.exif_transpose(image)
        rgb = _flatten(image)
        rgb.thumbnail((max_width, max_height), Image.LANCZOS)
        return rgb, image_format, frame_count, size


class App(tk.Tk):
    def __init__(self):
        global UI_SCALE
        UI_SCALE = enable_high_dpi()
        super().__init__()
        try:
            self.tk.call("tk", "scaling", UI_SCALE * 96 / 72)
        except tk.TclError:
            pass
        self.settings = app_config.load_settings()
        self.title(APP_TITLE)
        self.configure(bg=BG)

        self._queue: queue.Queue = queue.Queue()
        self._scan_token = 0
        self._analysis_token = 0
        self._cancel = threading.Event()
        self._analysis_running = False
        self._testing_model = False
        self._last_root = ""
        self._title_guard = False
        self._current_md5: str | None = None
        self._editing_model_id: str | None = None

        self.scan_result: funbox_core.ScanResult | None = None
        self.item_map: dict[str, funbox_core.StickerItem] = {}
        self.results: dict[str, vision.AnalysisResult] = {}
        self.errors: dict[str, str] = {}
        self.new_titles: dict[str, str] = {}
        self._analyzing: set[str] = set()
        self._thumbs: dict[str, ImageTk.PhotoImage] = {}
        self._preview_photo: ImageTk.PhotoImage | None = None
        self._combo_models: list[dict] = []

        self.path_var = tk.StringVar(value=self.settings.get("sticker_root", ""))
        self.status_var = tk.StringVar(value="就绪")
        self.engine_var = tk.StringVar(value="")
        self.summary_var = tk.StringVar(value="")
        self.progress_text_var = tk.StringVar(value="")
        self.detail_name_var = tk.StringVar(value="")
        self.detail_meta_var = tk.StringVar(value="")
        self.detail_current_var = tk.StringVar(value="")
        self.new_title_var = tk.StringVar(value="")

        self.separator_var = tk.StringVar(value=self.settings.get("separator", "+"))
        self.concurrency_var = tk.StringVar(value=str(self.settings.get("concurrency", 3)))
        self.timeout_var = tk.StringVar(value=str(self.settings.get("timeout", 120)))
        self.max_side_var = tk.StringVar(value=str(self.settings.get("image_max_side", 1568)))
        self.skip_existing_var = tk.BooleanVar(value=bool(self.settings.get("skip_existing", False)))
        self.minimize_to_tray_var = tk.BooleanVar(value=bool(self.settings.get("minimize_to_tray", False)))
        self.close_to_tray_var = tk.BooleanVar(value=bool(self.settings.get("close_to_tray", False)))
        self.m_name_var = tk.StringVar()
        self.m_url_var = tk.StringVar()
        self.m_key_var = tk.StringVar()
        self.m_model_var = tk.StringVar()
        self.show_key_var = tk.BooleanVar(value=False)

        self._setup_window()
        self._setup_style()
        self._build_ui()
        self._refresh_models()
        self._bind_events()
        self._setup_tray()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._poll_queue)
        self.after(250, self._initial_scan)

    # ------------------------------------------------------------------ UI
    def _setup_window(self) -> None:
        try:
            icon = resource_path("assets/icon.ico")
            if icon.is_file():
                self.iconbitmap(default=str(icon))
        except Exception:
            pass
        screen_w = self.winfo_screenwidth()
        screen_h = self.winfo_screenheight()
        width = min(px(1340), screen_w - px(80))
        height = min(px(860), screen_h - px(120))
        x = max(0, (screen_w - width) // 2)
        y = max(0, (screen_h - height) // 2 - px(20))
        self.geometry(f"{width}x{height}+{x}+{y}")
        self.minsize(min(px(1180), screen_w - px(60)), min(px(700), screen_h - px(80)))

    def _setup_style(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        self.option_add("*Font", FONT)
        self.option_add("*TCombobox*Listbox.background", FIELD)
        self.option_add("*TCombobox*Listbox.foreground", TEXT)
        self.option_add("*TCombobox*Listbox.selectBackground", ACCENT_DK)
        self.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
        self.option_add("*TCombobox*Listbox.font", FONT)

        style.configure(
            "TNotebook",
            background=BG,
            borderwidth=0,
            bordercolor=BG,
            lightcolor=BG,
            darkcolor=BG,
            tabmargins=(px(8), px(8), px(8), 0),
        )
        style.configure(
            "TNotebook.Tab",
            background=PANEL,
            foreground=MUTED,
            padding=(px(18), px(9)),
            font=FONT,
            borderwidth=0,
            bordercolor=PANEL,
            lightcolor=PANEL,
            darkcolor=PANEL,
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", BG)],
            foreground=[("selected", TEXT)],
            lightcolor=[("selected", BG), ("!selected", PANEL)],
            darkcolor=[("selected", BG), ("!selected", PANEL)],
            bordercolor=[("selected", BG), ("!selected", PANEL)],
            expand=[("selected", (0, 0, 0, 0))],
        )
        style.configure(
            "TCombobox",
            fieldbackground=FIELD,
            background=PANEL,
            foreground=TEXT,
            arrowcolor=TEXT,
            bordercolor=BORDER,
            lightcolor=PANEL,
            darkcolor=PANEL,
            padding=px(4),
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", FIELD), ("disabled", PANEL)],
            foreground=[("readonly", TEXT), ("disabled", MUTED)],
            selectbackground=[("readonly", FIELD)],
            selectforeground=[("readonly", TEXT)],
            background=[("readonly", PANEL)],
            arrowcolor=[("disabled", MUTED)],
        )
        style.configure(
            "TSpinbox",
            fieldbackground=FIELD,
            background=PANEL,
            foreground=TEXT,
            arrowcolor=TEXT,
            bordercolor=BORDER,
            lightcolor=PANEL,
            darkcolor=PANEL,
            padding=px(3),
        )
        style.map("TSpinbox", foreground=[("disabled", MUTED)])
        style.configure(
            "TCheckbutton",
            background=PANEL,
            foreground=TEXT,
            font=FONT,
            focuscolor=PANEL,
        )
        style.map(
            "TCheckbutton",
            background=[("active", PANEL)],
            indicatorcolor=[("selected", ACCENT), ("!selected", FIELD)],
        )
        style.configure(
            "Accent.Horizontal.TProgressbar",
            troughcolor=FIELD,
            background=ACCENT,
            bordercolor=PANEL,
            lightcolor=ACCENT,
            darkcolor=ACCENT,
        )
        style.configure(
            "Sticker.Treeview",
            background=FIELD,
            fieldbackground=FIELD,
            foreground=TEXT,
            rowheight=px(54),
            borderwidth=0,
            bordercolor=FIELD,
            lightcolor=FIELD,
            darkcolor=FIELD,
            font=FONT,
        )
        style.map(
            "Sticker.Treeview",
            background=[("selected", "#34483c")],
            foreground=[("selected", TEXT)],
        )
        style.configure(
            "Sticker.Treeview.Heading",
            background=PANEL,
            foreground=MUTED,
            relief="flat",
            font=FONT_BOLD,
            padding=(px(6), px(8)),
            borderwidth=0,
        )
        style.map("Sticker.Treeview.Heading", background=[("active", PANEL_2)])
        style.configure(
            "Model.Treeview",
            background=FIELD,
            fieldbackground=FIELD,
            foreground=TEXT,
            rowheight=px(30),
            borderwidth=0,
            bordercolor=FIELD,
            lightcolor=FIELD,
            darkcolor=FIELD,
            font=FONT,
        )
        style.map(
            "Model.Treeview",
            background=[("selected", "#34483c")],
            foreground=[("selected", TEXT)],
        )
        style.configure(
            "Model.Treeview.Heading",
            background=PANEL,
            foreground=MUTED,
            relief="flat",
            font=FONT_BOLD,
            padding=(px(4), px(6)),
            borderwidth=0,
        )
        style.map("Model.Treeview.Heading", background=[("active", PANEL_2)])
        style.configure("TPanedwindow", background=BG)
        for orientation in ("Vertical", "Horizontal"):
            scroll_style = f"Dark.{orientation}.TScrollbar"
            style.configure(
                scroll_style,
                background=PANEL_2,
                troughcolor=FIELD,
                bordercolor=FIELD,
                arrowcolor=MUTED,
                lightcolor=PANEL_2,
                darkcolor=PANEL_2,
                gripcount=0,
                arrowsize=px(14),
            )
            style.map(
                scroll_style,
                lightcolor=[("active", PANEL_2), ("!active", PANEL_2)],
                darkcolor=[("active", PANEL_2), ("!active", PANEL_2)],
                bordercolor=[("active", FIELD), ("!active", FIELD)],
            )
            style.map(
                scroll_style,
                background=[("active", ACCENT_DK), ("pressed", ACCENT_DK)],
                arrowcolor=[("active", TEXT)],
            )

    def _label(self, parent, text, fg=TEXT, bg=PANEL, font=FONT, **kwargs) -> tk.Label:
        return tk.Label(parent, text=text, fg=fg, bg=bg, font=font, bd=0, **kwargs)

    def _entry(self, parent, textvariable=None, show=None, width=None) -> tk.Entry:
        options = dict(
            textvariable=textvariable,
            bg=FIELD,
            fg=TEXT,
            disabledbackground=PANEL,
            disabledforeground=MUTED,
            insertbackground=TEXT,
            relief="flat",
            bd=0,
            highlightthickness=px(1),
            highlightbackground=BORDER,
            highlightcolor=ACCENT,
            font=FONT,
        )
        if show is not None:
            options["show"] = show
        if width is not None:
            options["width"] = width
        return tk.Entry(parent, **options)

    def _button(self, parent, text, command, kind="normal", width=None) -> tk.Button:
        palettes = {
            "normal": (PANEL_2, TEXT, "#464b50"),
            "accent": (ACCENT_DK, "#ffffff", "#4fa876"),
            "orange": (ORANGE_DK, "#ffffff", "#c07a48"),
            "ghost": (PANEL, MUTED, PANEL_2),
        }
        bg, fg, active = palettes.get(kind, palettes["normal"])
        options = dict(
            text=text,
            command=command,
            bg=bg,
            fg=fg,
            activebackground=active,
            activeforeground=fg,
            disabledforeground="#6a6f73",
            bd=0,
            relief="flat",
            highlightthickness=0,
            font=FONT,
            padx=px(12),
            pady=px(6),
            cursor="hand2",
        )
        if width is not None:
            options["width"] = width
        return tk.Button(parent, **options)

    def _build_ui(self) -> None:
        statusbar = tk.Frame(self, bg=PANEL)
        statusbar.pack(side="bottom", fill="x")
        self.minimize_button = self._button(statusbar, "最小化", self._minimize, kind="ghost")
        self.minimize_button.configure(font=FONT_SMALL, padx=px(8), pady=px(2))
        self.minimize_button.pack(side="right", padx=px(8), pady=px(2))
        self._label(
            statusbar, "", fg=MUTED, bg=PANEL, font=FONT_SMALL, textvariable=self.status_var, anchor="w", padx=px(12)
        ).pack(side="left", fill="x", expand=True, pady=px(4))
        self._label(
            statusbar, "", fg=MUTED, bg=PANEL, font=FONT_SMALL, textvariable=self.engine_var, anchor="e", padx=px(12)
        ).pack(side="right", pady=px(4))

        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill="both", expand=True, padx=0, pady=0)
        main_tab = tk.Frame(self.notebook, bg=BG)
        settings_tab = tk.Frame(self.notebook, bg=BG)
        self.notebook.add(main_tab, text="  表情包  ")
        self.notebook.add(settings_tab, text="  模型与设置  ")
        self._build_main_tab(main_tab)
        self._build_settings_tab(settings_tab)

    def _build_main_tab(self, parent: tk.Frame) -> None:
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(3, weight=1)

        header = tk.Frame(parent, bg=BG, padx=px(14), pady=px(10))
        header.grid(row=0, column=0, sticky="ew")
        self._label(header, APP_TITLE, fg=TEXT, bg=BG, font=FONT_TITLE).pack(side="left")
        self._label(
            header, "解析 Storage 表情包，把识别文字与表达信息写入 Config 备注", fg=MUTED, bg=BG, font=FONT_SMALL
        ).pack(side="left", padx=(px(14), 0), pady=(px(6), 0))
        self._label(header, f"v{APP_VERSION}", fg=MUTED, bg=BG, font=FONT_SMALL).pack(side="right", pady=(px(6), 0))

        path_bar = tk.Frame(parent, bg=PANEL, padx=px(12), pady=px(8))
        path_bar.grid(row=1, column=0, sticky="ew", padx=px(14))
        path_bar.columnconfigure(1, weight=1)
        self._label(path_bar, "表情包文件夹", fg=MUTED, bg=PANEL, font=FONT_SMALL).grid(
            row=0, column=0, padx=(0, px(10))
        )
        self.path_entry = self._entry(path_bar, self.path_var)
        self.path_entry.grid(row=0, column=1, sticky="ew", ipady=px(4))
        self.browse_button = self._button(path_bar, "浏览…", self._choose_folder)
        self.browse_button.grid(row=0, column=2, padx=(px(8), 0))
        self.scan_button = self._button(path_bar, "扫描", self._start_scan, kind="accent")
        self.scan_button.grid(row=0, column=3, padx=(px(6), 0))

        toolbar = tk.Frame(parent, bg=BG, padx=px(14), pady=px(10))
        toolbar.grid(row=2, column=0, sticky="ew")
        self._label(toolbar, "模型", fg=MUTED, bg=BG, font=FONT_SMALL).pack(side="left")
        self.model_combo = ttk.Combobox(toolbar, state="readonly", width=32)
        self.model_combo.pack(side="left", padx=(px(6), px(12)))
        self.analyze_sel_button = self._button(toolbar, "解析选中", self._analyze_selected, kind="accent")
        self.analyze_sel_button.pack(side="left", padx=(0, px(6)))
        self.analyze_all_button = self._button(toolbar, "解析全部", self._analyze_all, kind="normal")
        self.analyze_all_button.pack(side="left", padx=(0, px(6)))
        self.stop_button = self._button(toolbar, "停止", self._stop_analysis, kind="ghost")
        self.stop_button.pack(side="left")
        self.stop_button.configure(state="disabled")
        self.apply_button = self._button(toolbar, "写入 Config", self._apply_titles, kind="orange")
        self.apply_button.pack(side="right")

        paned = ttk.Panedwindow(parent, orient=tk.HORIZONTAL)
        paned.grid(row=3, column=0, sticky="nsew", padx=px(14))
        left = tk.Frame(paned, bg=BG)
        left.rowconfigure(0, weight=1)
        left.columnconfigure(0, weight=1)
        right = tk.Frame(paned, bg=PANEL, padx=px(12), pady=px(12))
        paned.add(left, weight=4)
        paned.add(right, weight=1)

        columns = ("file", "packs", "current", "new", "status")
        self.tree = ttk.Treeview(
            left,
            columns=columns,
            show="tree headings",
            style="Sticker.Treeview",
            selectmode="extended",
        )
        self.tree.heading("#0", text="预览")
        self.tree.column("#0", width=px(72), minwidth=px(72), stretch=False, anchor="center")
        headings = {
            "file": "文件",
            "packs": "所属包",
            "current": "当前备注",
            "new": "新备注",
            "status": "状态",
        }
        widths = {"file": px(110), "packs": px(120), "current": px(190), "new": px(220), "status": px(75)}
        for column in columns:
            self.tree.heading(column, text=headings[column])
            self.tree.column(
                column,
                width=widths[column],
                minwidth=px(60),
                stretch=column in ("current", "new"),
                anchor="w",
            )
        self.tree.grid(row=0, column=0, sticky="nsew")
        ysb = ttk.Scrollbar(
            left, orient="vertical", command=self.tree.yview, style="Dark.Vertical.TScrollbar"
        )
        ysb.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=ysb.set)
        self.tree.tag_configure("success", foreground=ACCENT)
        self.tree.tag_configure("error", foreground=RED)
        self.tree.tag_configure("missing", foreground="#8a8f94")
        self.tree.tag_configure("running", foreground=YELLOW)
        self.tree.tag_configure("pending", foreground=ORANGE)
        self.tree.tag_configure("muted", foreground=MUTED)

        self._build_detail_panel(right)

        bottom = tk.Frame(parent, bg=BG, padx=px(14), pady=px(6))
        bottom.grid(row=4, column=0, sticky="ew")
        self.progress = ttk.Progressbar(
            bottom, style="Accent.Horizontal.TProgressbar", mode="determinate", length=px(220)
        )
        self.progress.pack(side="left")
        self._label(
            bottom, "", fg=MUTED, bg=BG, font=FONT_SMALL, textvariable=self.progress_text_var
        ).pack(side="left", padx=(px(10), 0))
        self._label(
            bottom, "", fg=MUTED, bg=BG, font=FONT_SMALL, textvariable=self.summary_var
        ).pack(side="right")
        tk.Frame(parent, bg=BG, height=px(10)).grid(row=5, column=0)

    def _build_detail_panel(self, right: tk.Frame) -> None:
        right.columnconfigure(0, weight=1)
        right.rowconfigure(7, weight=1)

        header = tk.Frame(right, bg=PANEL)
        header.grid(row=0, column=0, sticky="ew")
        self._label(header, "详情", fg=TEXT, bg=PANEL, font=FONT_BOLD).pack(side="left")
        self.detail_status_label = self._label(header, "", fg=MUTED, bg=PANEL, font=FONT_SMALL)
        self.detail_status_label.pack(side="right")

        preview_holder = tk.Frame(right, bg=FIELD, height=px(220))
        preview_holder.grid(row=1, column=0, sticky="ew", pady=(px(10), px(8)))
        preview_holder.grid_propagate(False)
        self.preview_label = tk.Label(
            preview_holder, bg=FIELD, fg=MUTED, text="选择左侧表情包", font=FONT_SMALL, bd=0
        )
        self.preview_label.pack(fill="both", expand=True)

        self._label(
            right, "", fg=TEXT, bg=PANEL, font=FONT_BOLD, textvariable=self.detail_name_var, anchor="w",
            justify="left", wraplength=px(305),
        ).grid(row=2, column=0, sticky="ew")
        self._label(
            right, "", fg=MUTED, bg=PANEL, font=FONT_SMALL, textvariable=self.detail_meta_var, anchor="w",
            justify="left", wraplength=px(305),
        ).grid(row=3, column=0, sticky="ew", pady=(px(2), px(6)))
        self._label(
            right, "", fg=TEXT, bg=PANEL, font=FONT_SMALL, textvariable=self.detail_current_var, anchor="w",
            justify="left", wraplength=px(305),
        ).grid(row=4, column=0, sticky="ew", pady=(0, px(8)))

        title_row = tk.Frame(right, bg=PANEL)
        title_row.grid(row=5, column=0, sticky="ew")
        title_row.columnconfigure(1, weight=1)
        self._label(title_row, "新备注名", fg=MUTED, bg=PANEL, font=FONT_SMALL).grid(row=0, column=0, padx=(0, px(8)))
        self.new_title_entry = self._entry(title_row, self.new_title_var)
        self.new_title_entry.grid(row=0, column=1, sticky="ew", ipady=px(4))

        result_frame = tk.Frame(right, bg=PANEL)
        result_frame.grid(row=7, column=0, sticky="nsew", pady=(px(8), px(8)))
        result_frame.rowconfigure(0, weight=1)
        result_frame.columnconfigure(0, weight=1)
        self.result_text = tk.Text(
            result_frame,
            height=5,
            width=30,
            bg=FIELD,
            fg=TEXT,
            insertbackground=TEXT,
            relief="flat",
            bd=0,
            wrap="word",
            padx=px(8),
            pady=px(8),
            highlightthickness=px(1),
            highlightbackground=BORDER,
            font=FONT_SMALL,
            state="disabled",
        )
        self.result_text.grid(row=0, column=0, sticky="nsew")
        result_scroll = ttk.Scrollbar(
            result_frame, orient="vertical", command=self.result_text.yview, style="Dark.Vertical.TScrollbar"
        )
        result_scroll.grid(row=0, column=1, sticky="ns")
        self.result_text.configure(yscrollcommand=result_scroll.set)

        buttons = tk.Frame(right, bg=PANEL)
        buttons.grid(row=8, column=0, sticky="ew")
        self.open_image_button = self._button(buttons, "打开图片", self._open_image, kind="ghost")
        self.open_image_button.pack(side="left")
        self.reanalyze_button = self._button(buttons, "重新解析", self._reanalyze_current, kind="accent")
        self.reanalyze_button.pack(side="left", padx=(px(6), 0))
        self.clear_button = self._button(buttons, "清除结果", self._clear_current, kind="ghost")
        self.clear_button.pack(side="right")

    def _build_settings_tab(self, parent: tk.Frame) -> None:
        parent.columnconfigure(0, weight=0, minsize=px(400))
        parent.columnconfigure(1, weight=1)
        parent.rowconfigure(0, weight=1)
        left = tk.Frame(parent, bg=PANEL, padx=px(16), pady=px(14))
        left.grid(row=0, column=0, sticky="nsew", padx=(px(14), px(8)), pady=px(14))
        right = tk.Frame(parent, bg=PANEL, padx=px(16), pady=px(14))
        right.grid(row=0, column=1, sticky="nsew", padx=(px(8), px(14)), pady=px(14))

        self._label(left, "识别设置", fg=TEXT, bg=PANEL, font=FONT_BOLD).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, px(12))
        )
        row = 1
        self._label(left, "文字与表达之间的分隔符", fg=MUTED, bg=PANEL, font=FONT_SMALL).grid(
            row=row, column=0, sticky="w"
        )
        separator_entry = self._entry(left, self.separator_var, width=14)
        separator_entry.grid(row=row + 1, column=0, sticky="w", ipady=px(4), pady=(px(4), px(12)))
        row += 2

        self._label(left, "并发解析数（1~10）", fg=MUTED, bg=PANEL, font=FONT_SMALL).grid(
            row=row, column=0, sticky="w"
        )
        ttk.Spinbox(left, from_=1, to=10, textvariable=self.concurrency_var, width=10).grid(
            row=row + 1, column=0, sticky="w", pady=(px(4), px(12))
        )
        row += 2

        self._label(left, "请求超时（秒）", fg=MUTED, bg=PANEL, font=FONT_SMALL).grid(
            row=row, column=0, sticky="w"
        )
        ttk.Spinbox(left, from_=10, to=600, increment=10, textvariable=self.timeout_var, width=10).grid(
            row=row + 1, column=0, sticky="w", pady=(px(4), px(12))
        )
        row += 2

        self._label(left, "图片最长边（像素）", fg=MUTED, bg=PANEL, font=FONT_SMALL).grid(
            row=row, column=0, sticky="w"
        )
        ttk.Spinbox(left, from_=512, to=4096, increment=128, textvariable=self.max_side_var, width=10).grid(
            row=row + 1, column=0, sticky="w", pady=(px(4), px(12))
        )
        row += 2

        ttk.Checkbutton(
            left, text="写入时跳过已有备注", variable=self.skip_existing_var
        ).grid(row=row, column=0, sticky="w", pady=(0, px(12)))
        row += 1
        ttk.Checkbutton(
            left, text="最小化时收到任务栏托盘", variable=self.minimize_to_tray_var
        ).grid(row=row, column=0, sticky="w", pady=(0, px(12)))
        row += 1
        ttk.Checkbutton(
            left, text="关闭时收到任务栏托盘", variable=self.close_to_tray_var
        ).grid(row=row, column=0, sticky="w", pady=(0, px(12)))
        row += 1
        self._button(left, "保存设置", self._save_preferences, kind="accent").grid(
            row=row, column=0, sticky="w", pady=(0, px(8))
        )
        row += 1
        self.open_config_button = self._button(left, "打开 Config 目录", self._open_config_dir, kind="ghost")
        self.open_config_button.grid(row=row, column=0, sticky="w", pady=(0, px(14)))
        row += 1
        self._label(
            left,
            "备注规则：图中有清晰文字时生成「文字+表达信息」，没有文字时只写入「表达信息」。\n"
            "写入只修改 Config 中的 custom_title 字段，备份保存在 Sticker/ConfigBackup 下。\n"
            "托盘选项保存后生效；托盘图标可显示主窗口、解析全部、停止解析或退出。\n"
            "分隔符修改只影响之后的解析结果。",
            fg=MUTED,
            bg=PANEL,
            font=FONT_SMALL,
            justify="left",
            wraplength=px(350),
        ).grid(row=row, column=0, columnspan=2, sticky="w")

        self._label(right, "模型", fg=TEXT, bg=PANEL, font=FONT_BOLD).grid(
            row=0, column=0, sticky="w", pady=(0, px(10))
        )
        model_frame = tk.Frame(right, bg=PANEL)
        model_frame.grid(row=1, column=0, sticky="nsew")
        model_frame.columnconfigure(0, weight=1)
        model_frame.rowconfigure(0, weight=1)
        right.rowconfigure(1, weight=1)
        self.model_tree = ttk.Treeview(
            model_frame,
            columns=("name", "model", "url"),
            show="headings",
            height=7,
            style="Model.Treeview",
            selectmode="browse",
        )
        self.model_tree.heading("name", text="名称")
        self.model_tree.heading("model", text="模型 ID")
        self.model_tree.heading("url", text="接口地址")
        self.model_tree.column("name", width=px(150), minwidth=px(110))
        self.model_tree.column("model", width=px(160), minwidth=px(110))
        self.model_tree.column("url", width=px(240), minwidth=px(140), stretch=True)
        self.model_tree.grid(row=0, column=0, sticky="nsew")
        model_ysb = ttk.Scrollbar(
            model_frame, orient="vertical", command=self.model_tree.yview, style="Dark.Vertical.TScrollbar"
        )
        model_ysb.grid(row=0, column=1, sticky="ns")
        self.model_tree.configure(yscrollcommand=model_ysb.set)

        model_buttons = tk.Frame(right, bg=PANEL)
        model_buttons.grid(row=2, column=0, sticky="w", pady=(px(8), px(10)))
        self._button(model_buttons, "新增", self._new_model, kind="ghost").pack(side="left")
        self._button(model_buttons, "删除", self._delete_model, kind="ghost").pack(side="left", padx=(px(6), 0))
        self.test_model_button = self._button(model_buttons, "测试连接", self._test_model, kind="accent")
        self.test_model_button.pack(side="left", padx=(px(6), 0))

        editor = tk.Frame(right, bg=PANEL)
        editor.grid(row=3, column=0, sticky="ew")
        editor.columnconfigure(1, weight=1)
        fields = [
            ("名称", self.m_name_var, None),
            ("接口地址", self.m_url_var, None),
            ("API Key", self.m_key_var, "•"),
            ("模型 ID", self.m_model_var, None),
        ]
        for index, (label_text, variable, show) in enumerate(fields):
            self._label(editor, label_text, fg=MUTED, bg=PANEL, font=FONT_SMALL).grid(
                row=index, column=0, sticky="w", padx=(0, px(10)), pady=px(3)
            )
            entry = self._entry(editor, variable, show=show)
            entry.grid(row=index, column=1, sticky="ew", ipady=px(4), pady=px(3))
            if label_text == "API Key":
                self.key_entry = entry

        options = tk.Frame(right, bg=PANEL)
        options.grid(row=4, column=0, sticky="w", pady=(px(4), px(8)))
        ttk.Checkbutton(
            options, text="显示密钥", variable=self.show_key_var, command=self._toggle_key_visibility
        ).pack(side="left")
        self._button(options, "保存模型", self._save_model, kind="accent").pack(side="left", padx=(px(12), 0))

        import_buttons = tk.Frame(right, bg=PANEL)
        import_buttons.grid(row=5, column=0, sticky="w", pady=(px(4), px(6)))
        self._button(import_buttons, "导入 JSON…", self._import_json, kind="ghost").pack(side="left")
        self._button(import_buttons, "从 MaiBot 导入…", self._import_maibot, kind="ghost").pack(
            side="left", padx=(px(6), 0)
        )
        self._button(import_buttons, "导出 JSON…", self._export_json, kind="ghost").pack(
            side="left", padx=(px(6), 0)
        )
        self._label(
            right,
            "仅支持 OpenAI 兼容的 /chat/completions 视觉模型。\n"
            "MaiBot 导入请选择 host/model_catalog.toml，会自动读取其中 visual = true 的模型与 API 配置。",
            fg=MUTED,
            bg=PANEL,
            font=FONT_SMALL,
            justify="left",
            wraplength=px(560),
        ).grid(row=6, column=0, sticky="w")

    def _bind_events(self) -> None:
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.bind("<Double-1>", lambda _event: self._open_image())
        self.path_entry.bind("<Return>", lambda _event: self._start_scan())
        self.model_combo.bind("<<ComboboxSelected>>", self._on_model_changed)
        self.model_tree.bind("<<TreeviewSelect>>", self._on_model_select)
        self.new_title_var.trace_add("write", self._on_title_var_changed)
        self.bind("<F5>", lambda _event: self._start_scan())

    # ------------------------------------------------------------- utilities
    def _set_status(self, text: str) -> None:
        self.status_var.set(text)

    def _set_text(self, widget: tk.Text, text: str) -> None:
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", text)
        widget.configure(state="disabled")

    def _toggle_key_visibility(self) -> None:
        self.key_entry.configure(show="" if self.show_key_var.get() else "•")

    def _set_new_title_entry(self, value: str) -> None:
        self._title_guard = True
        self.new_title_var.set(value)
        self._title_guard = False

    # ---------------------------------------------------------------- scan
    def _choose_folder(self) -> None:
        initial = self.path_var.get().strip() or str(Path.home())
        chosen = filedialog.askdirectory(title="选择 FUNBOX 的 Sticker 文件夹", initialdir=initial)
        if chosen:
            self.path_var.set(chosen)
            self._start_scan()

    def _initial_scan(self) -> None:
        root = self.path_var.get().strip()
        if root and Path(root).is_dir():
            self._start_scan()
        else:
            self._set_status("请选择 Sticker 文件夹，并在「模型与设置」中配置视觉模型。")

    def _start_scan(self) -> None:
        if self._analysis_running:
            return
        root = self.path_var.get().strip()
        if not root:
            messagebox.showinfo("提示", "请先选择 Sticker 文件夹。")
            return
        path = Path(root)
        try:
            config_dir, _ = funbox_core.locate_dirs(path)
        except funbox_core.FunboxError as exc:
            messagebox.showerror("文件夹无效", str(exc))
            return

        same_root = bool(self._last_root) and Path(self._last_root) == path
        if not same_root:
            self.results.clear()
            self.errors.clear()
            self.new_titles.clear()
            self._analyzing.clear()
        self._last_root = str(path)
        self.settings["sticker_root"] = str(path)
        app_config.save_settings(self.settings)

        self._scan_token += 1
        token = self._scan_token
        self.scan_result = None
        self.item_map.clear()
        self._thumbs.clear()
        self._current_md5 = None
        self._preview_photo = None
        self.tree.delete(*self.tree.get_children())
        self.preview_label.configure(image="", text="正在扫描…")
        self._set_text(self.result_text, "")
        self.detail_name_var.set("")
        self.detail_meta_var.set("")
        self.detail_current_var.set("")
        self.detail_status_label.configure(text="")
        self.summary_var.set("")
        self.scan_button.configure(state="disabled", text="扫描中…")
        self.browse_button.configure(state="disabled")
        self._set_status(f"正在扫描 {config_dir.parent} …")

        def work() -> None:
            try:
                result = funbox_core.scan_sticker_folder(path)
            except Exception as exc:
                self._queue.put(("scan_error", token, str(exc)))
                return
            self._queue.put(("scan_done", token, result))

        threading.Thread(target=work, daemon=True).start()

    def _handle_scan_done(self, token: int, result: funbox_core.ScanResult) -> None:
        if token != self._scan_token:
            return
        self.scan_button.configure(state="normal", text="扫描")
        self.browse_button.configure(state="normal")
        self.scan_result = result
        valid_md5 = {item.md5 for item in result.items}
        self.results = {key: value for key, value in self.results.items() if key in valid_md5}
        self.errors = {key: value for key, value in self.errors.items() if key in valid_md5}
        self.new_titles = {key: value for key, value in self.new_titles.items() if key in valid_md5}
        self.item_map = {item.md5: item for item in result.items}

        for item in result.items:
            status, tag = self._row_status(item)
            self.tree.insert(
                "",
                "end",
                iid=item.md5,
                values=(
                    item.md5,
                    "、".join(item.pack_names) or "—",
                    item.current_title or "—",
                    self.new_titles.get(item.md5, ""),
                    status,
                ),
                tags=(tag,),
            )

        self.summary_var.set(
            f"共 {len(result.items)} 个表情包"
            + (f" · 缺文件 {result.missing_files}" if result.missing_files else "")
            + (f" · 未入库 {result.orphan_files}" if result.orphan_files else "")
        )
        status = f"扫描完成：{len(result.items)} 个表情包"
        if result.warnings:
            status += f" · {result.warnings[0]}"
        self._set_status(status)
        if result.warnings:
            for warning in result.warnings:
                print("[warn]", warning)

        if result.items:
            first = result.items[0].md5
            self.tree.selection_set(first)
            self.tree.focus(first)
            self._show_detail(first)
        else:
            self.preview_label.configure(image="", text="没有找到表情包配置")

        self._start_thumbnail_loader(token, [item for item in result.items if item.path])

    def _handle_scan_error(self, token: int, message: str) -> None:
        if token != self._scan_token:
            return
        self.scan_button.configure(state="normal", text="扫描")
        self.browse_button.configure(state="normal")
        self.preview_label.configure(image="", text="扫描失败")
        self._set_status("扫描失败")
        messagebox.showerror("扫描失败", message)

    def _start_thumbnail_loader(self, token: int, items: list[funbox_core.StickerItem]) -> None:
        pending: queue.Queue = queue.Queue()
        for item in items:
            pending.put(item)

        def work() -> None:
            while token == self._scan_token:
                try:
                    item = pending.get_nowait()
                except queue.Empty:
                    return
                if item.path is None:
                    continue
                try:
                    image = make_thumbnail(item.path, px(40))
                except Exception:
                    continue
                self._queue.put(("thumb", token, item.md5, image))

        for _ in range(4):
            threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------ selection
    def _row_status(self, item: funbox_core.StickerItem) -> tuple[str, str]:
        if item.path is None:
            return "文件缺失", "missing"
        if item.md5 in self._analyzing:
            return "解析中", "running"
        new_title = self.new_titles.get(item.md5, "")
        if new_title and item.fully_titled(new_title):
            return "已写入", "success"
        if item.md5 in self.errors:
            return "失败", "error"
        if item.md5 in self.results:
            return "成功", "success"
        if new_title:
            return "待写入", "pending"
        return "待解析", "muted"

    def _update_row(self, md5: str) -> None:
        item = self.item_map.get(md5)
        if item is None or not self.tree.exists(md5):
            return
        status, tag = self._row_status(item)
        self.tree.item(
            md5,
            values=(
                item.md5,
                "、".join(item.pack_names) or "—",
                item.current_title or "—",
                self.new_titles.get(md5, ""),
                status,
            ),
            tags=(tag,),
        )

    def _on_select(self, _event=None) -> None:
        selection = self.tree.selection()
        if selection:
            self._show_detail(selection[0])

    def _show_detail(self, md5: str, preserve_entry: bool = False) -> None:
        item = self.item_map.get(md5)
        if item is None:
            return
        self._current_md5 = md5
        self.detail_name_var.set(f"文件 {item.md5}")
        self.detail_current_var.set("当前备注：" + (item.current_title or "（空）"))
        meta_parts = ["所属包：" + ("、".join(item.pack_names) or "—")]
        self._preview_photo = None
        if item.path is None:
            self.preview_label.configure(image="", text="Storage 中找不到对应图片文件")
            self.detail_meta_var.set(" · ".join(meta_parts) + " · 文件缺失")
        else:
            try:
                preview, image_format, frames, size = load_preview(item.path, px(300), px(210))
                self._preview_photo = ImageTk.PhotoImage(preview)
                self.preview_label.configure(image=self._preview_photo, text="")
                detail = f"{image_format} · {size[0]}×{size[1]}"
                if frames > 1:
                    detail += f" · {frames} 帧动图"
                self.detail_meta_var.set(" · ".join(meta_parts + [detail]))
            except Exception as exc:
                self.preview_label.configure(image="", text="图片读取失败")
                self.detail_meta_var.set(" · ".join(meta_parts) + f" · 读取失败：{exc}")

        status, _tag = self._row_status(item)
        colors = {
            "文件缺失": MUTED,
            "解析中": YELLOW,
            "失败": RED,
            "成功": ACCENT,
            "已写入": ACCENT,
            "待写入": ORANGE,
            "待解析": MUTED,
        }
        self.detail_status_label.configure(text=status, fg=colors.get(status, MUTED))

        if not preserve_entry:
            self._set_new_title_entry(self.new_titles.get(md5, ""))
        lines = []
        result = self.results.get(md5)
        if result:
            lines.append(f"识别文字：{result.text or '（无）'}")
            lines.append(f"表达信息：{result.expression or '（无）'}")
            lines.append(f"生成备注：{result.title}")
        if md5 in self.errors:
            if lines:
                lines.append("")
            lines.append(f"错误：{self.errors[md5]}")
        if not lines:
            lines.append("尚未解析。选择模型后点击「解析选中」或「解析全部」。")
        self._set_text(self.result_text, "\n".join(lines))

        state = "normal" if item.path is not None and not self._analysis_running else "disabled"
        self.reanalyze_button.configure(state=state)
        self.open_image_button.configure(state="normal" if item.path is not None else "disabled")
        self.clear_button.configure(state="normal")

    def _on_title_var_changed(self, *_args) -> None:
        if self._title_guard or not self._current_md5:
            return
        md5 = self._current_md5
        value = self.new_title_var.get().strip()
        if value:
            self.new_titles[md5] = value
        else:
            self.new_titles.pop(md5, None)
        self._update_row(md5)
        item = self.item_map.get(md5)
        if item is not None:
            status, _tag = self._row_status(item)
            self.detail_status_label.configure(text=status)

    # ------------------------------------------------------------- analysis
    def _active_model(self) -> dict | None:
        index = self.model_combo.current()
        if index < 0 or index >= len(self._combo_models):
            return None
        return self._combo_models[index]

    def _require_model(self) -> dict | None:
        model = self._active_model()
        if model is None:
            messagebox.showinfo("尚未配置模型", "请先在「模型与设置」中添加并选择一个视觉模型。")
            self.notebook.select(1)
            return None
        return model

    def _selected_items(self) -> list[funbox_core.StickerItem]:
        items = []
        for md5 in self.tree.selection():
            item = self.item_map.get(md5)
            if item is not None:
                items.append(item)
        return items

    def _analyze_selected(self) -> None:
        items = self._selected_items()
        if not items:
            messagebox.showinfo("提示", "请先在列表中选择要解析的表情包。")
            return
        self._start_analysis(items, confirm=False)

    def _analyze_all(self) -> None:
        if self.scan_result is None:
            messagebox.showinfo("提示", "请先扫描 Sticker 文件夹。")
            return
        self._start_analysis(self.scan_result.items, confirm=True)

    def _reanalyze_current(self) -> None:
        if not self._current_md5:
            return
        item = self.item_map.get(self._current_md5)
        if item is None or item.path is None:
            messagebox.showinfo("提示", "该表情包缺少图片文件，无法解析。")
            return
        self._start_analysis([item], confirm=False)

    def _start_analysis(self, items: list[funbox_core.StickerItem], confirm: bool) -> None:
        if self._analysis_running:
            return
        model = self._require_model()
        if model is None:
            return
        tasks = [(item.md5, item.path) for item in items if item.path is not None]
        if not tasks:
            messagebox.showinfo("提示", "没有可解析的图片文件。")
            return
        if confirm and len(tasks) > 10:
            if not messagebox.askyesno(
                "开始解析",
                f"将调用模型解析 {len(tasks)} 个表情包，可能产生费用。\n是否继续？",
            ):
                return

        self._analysis_running = True
        self._analysis_token += 1
        token = self._analysis_token
        self._cancel.clear()
        self._analyzing.clear()
        self._analyzing.update(md5 for md5, _path in tasks)
        for md5, _path in tasks:
            self.errors.pop(md5, None)
            self._update_row(md5)

        self._batch_success = 0
        self._batch_fail = 0
        self._batch_skipped = 0
        self._batch_total = len(tasks)
        self.progress.configure(maximum=len(tasks), value=0)
        self.progress_text_var.set(f"0 / {len(tasks)}")
        self._set_running_ui(True)
        self._set_status(f"正在解析 {len(tasks)} 个表情包…")

        model_snapshot = dict(model)
        separator = self.separator_var.get()
        timeout = self._int_setting(self.timeout_var, 120, 10, 600)
        max_side = self._int_setting(self.max_side_var, 1568, 512, 4096)
        concurrency = self._int_setting(self.concurrency_var, 3, 1, 10)
        pending = deque(tasks)

        def worker(md5: str, path: Path) -> None:
            if self._cancel.is_set():
                self._queue.put(("analyze_skip", token, md5))
                return
            self._queue.put(("analyze_status", token, md5))
            try:
                result = vision.analyze_sticker(
                    model_snapshot,
                    path,
                    timeout=timeout,
                    max_side=max_side,
                    separator=separator,
                )
            except Exception as exc:
                self._queue.put(("analyze_fail", token, md5, str(exc)))
                return
            self._queue.put(("analyze_ok", token, md5, result))

        def manager() -> None:
            running: set = set()
            with ThreadPoolExecutor(max_workers=concurrency) as executor:
                while (pending and not self._cancel.is_set()) or running:
                    while pending and not self._cancel.is_set() and len(running) < concurrency:
                        md5, path = pending.popleft()
                        running.add(executor.submit(worker, md5, path))
                    if not running:
                        break
                    _done, not_done = wait(running, timeout=0.2, return_when=FIRST_COMPLETED)
                    running = set(not_done)
                if self._cancel.is_set():
                    while pending:
                        md5, _path = pending.popleft()
                        self._queue.put(("analyze_skip", token, md5))
            self._queue.put(("batch_done", token, self._cancel.is_set()))

        threading.Thread(target=manager, daemon=True).start()

    def _stop_analysis(self) -> None:
        if not self._analysis_running:
            return
        self._cancel.set()
        self._set_status("正在停止…当前请求会自然结束。")
        self.stop_button.configure(state="disabled")

    def _set_running_ui(self, running: bool) -> None:
        state = "disabled" if running else "normal"
        self.analyze_sel_button.configure(state=state)
        self.analyze_all_button.configure(state=state)
        self.apply_button.configure(state=state)
        self.scan_button.configure(state=state, text="扫描")
        self.browse_button.configure(state=state)
        self.path_entry.configure(state=state)
        self.stop_button.configure(state="normal" if running else "disabled")
        self.model_combo.configure(state="disabled" if running else "readonly")
        self.reanalyze_button.configure(
            state="normal" if (not running and self._current_md5 in self.item_map and
                               self.item_map[self._current_md5].path is not None) else "disabled"
        )

    def _handle_analyze_ok(self, token: int, md5: str, result: vision.AnalysisResult) -> None:
        if token != self._analysis_token:
            return
        self._analyzing.discard(md5)
        self.errors.pop(md5, None)
        self.results[md5] = result
        self.new_titles[md5] = result.title
        self._batch_success += 1
        self._advance_progress(token)
        self._update_row(md5)
        if self._current_md5 == md5:
            preserve_entry = self.focus_get() is self.new_title_entry
            self._show_detail(md5, preserve_entry=preserve_entry)

    def _handle_analyze_fail(self, token: int, md5: str, message: str) -> None:
        if token != self._analysis_token:
            return
        self._analyzing.discard(md5)
        self.errors[md5] = message or "未知错误"
        self._batch_fail += 1
        self._advance_progress(token)
        self._update_row(md5)
        if self._current_md5 == md5:
            self._show_detail(md5)

    def _handle_analyze_skip(self, token: int, md5: str) -> None:
        if token != self._analysis_token:
            return
        self._analyzing.discard(md5)
        self._batch_skipped += 1
        self._advance_progress(token)
        self._update_row(md5)

    def _advance_progress(self, token: int) -> None:
        if token != self._analysis_token:
            return
        finished = self._batch_success + self._batch_fail + self._batch_skipped
        self.progress.configure(value=finished)
        self.progress_text_var.set(f"{finished} / {self._batch_total}")

    def _handle_batch_done(self, token: int, stopped: bool) -> None:
        if token != self._analysis_token:
            return
        self._analysis_running = False
        self._analyzing.clear()
        self._set_running_ui(False)
        parts = [f"成功 {self._batch_success}"]
        if self._batch_fail:
            parts.append(f"失败 {self._batch_fail}")
        if self._batch_skipped:
            parts.append(f"未执行 {self._batch_skipped}")
        prefix = "已停止" if stopped else "解析完成"
        self._set_status(f"{prefix}：" + "，".join(parts))
        self.progress_text_var.set(" · ".join(parts))
        if self._current_md5:
            self._show_detail(self._current_md5)

    # ---------------------------------------------------------------- apply
    def _apply_titles(self) -> None:
        if self._analysis_running:
            return
        if self.scan_result is None:
            messagebox.showinfo("提示", "请先扫描 Sticker 文件夹。")
            return
        titles = {md5: title for md5, title in self.new_titles.items() if title.strip()}
        if not titles:
            messagebox.showinfo("提示", "没有可写入的新备注。")
            return
        if not messagebox.askyesno(
            "写入备注",
            f"将把 {len(titles)} 个表情包的新备注写入 Config，仅修改 custom_title 字段。\n"
            "写入前会在 Sticker/ConfigBackup 下生成带时间戳的备份。是否继续？",
        ):
            return
        try:
            result = funbox_core.apply_titles(
                self.scan_result.root, titles, skip_existing=self.skip_existing_var.get()
            )
        except Exception as exc:
            messagebox.showerror("写入失败", str(exc))
            return

        message = f"已更新 {result.updated_entries} 条备注，涉及 {result.changed_files} 个配置文件。"
        if result.skipped_existing:
            message += f"\n跳过 {result.skipped_existing} 条已有备注。"
        if result.backup_dir is not None:
            message += f"\n备份目录：{result.backup_dir}"
        if result.errors:
            messagebox.showwarning("部分写入失败", message + "\n\n" + "\n".join(result.errors))
        else:
            messagebox.showinfo("写入完成", message)
        self._set_status("备注已写入 Config")
        self._start_scan()

    # ------------------------------------------------------------- settings
    def _int_setting(self, variable: tk.StringVar, default: int, low: int, high: int) -> int:
        try:
            value = int(variable.get())
        except (TypeError, ValueError):
            value = default
        return max(low, min(high, value))

    def _save_preferences(self) -> None:
        self.settings["separator"] = self.separator_var.get()
        self.settings["concurrency"] = self._int_setting(self.concurrency_var, 3, 1, 10)
        self.settings["timeout"] = self._int_setting(self.timeout_var, 120, 10, 600)
        self.settings["image_max_side"] = self._int_setting(self.max_side_var, 1568, 512, 4096)
        self.settings["skip_existing"] = bool(self.skip_existing_var.get())
        self.settings["minimize_to_tray"] = bool(self.minimize_to_tray_var.get())
        self.settings["close_to_tray"] = bool(self.close_to_tray_var.get())
        self.concurrency_var.set(str(self.settings["concurrency"]))
        self.timeout_var.set(str(self.settings["timeout"]))
        self.max_side_var.set(str(self.settings["image_max_side"]))
        if "sticker_root" not in self.settings:
            self.settings["sticker_root"] = self.path_var.get().strip()
        try:
            app_config.save_settings(self.settings)
        except OSError as exc:
            messagebox.showerror("保存失败", f"无法保存设置：{exc}")
            return
        if self._tray_wanted():
            self._run_tray_icon()
        elif self._tray_running:
            self._stop_tray_icon()
        self._set_status("设置已保存")

    def _open_config_dir(self) -> None:
        try:
            if self.scan_result is not None:
                target = self.scan_result.config_dir
            else:
                target, _ = funbox_core.locate_dirs(self.path_var.get().strip())
            os.startfile(str(target))
        except Exception as exc:
            messagebox.showerror("无法打开", str(exc))

    # ---------------------------------------------------------------- models
    def _refresh_models(self) -> None:
        models = self.settings.get("models", [])
        self._combo_models = models
        names = [model.get("name") or model.get("model", "") for model in models]
        self.model_combo.configure(values=names)
        active_id = self.settings.get("model_id", "")
        active_index = next((i for i, model in enumerate(models) if model.get("id") == active_id), None)
        if models and active_index is None:
            active_index = 0
            self.settings["model_id"] = models[0].get("id", "")
        if active_index is None:
            self.model_combo.set("")
            self.engine_var.set("未配置模型")
        else:
            self.model_combo.current(active_index)
            active = models[active_index]
            self.engine_var.set(f"模型：{active.get('name') or active.get('model')}")

        self.model_tree.delete(*self.model_tree.get_children())
        for model in models:
            self.model_tree.insert(
                "",
                "end",
                iid=model["id"],
                values=(model.get("name", ""), model.get("model", ""), model.get("base_url", "")),
            )

    def _on_model_changed(self, _event=None) -> None:
        model = self._active_model()
        if model is None:
            return
        self.settings["model_id"] = model.get("id", "")
        app_config.save_settings(self.settings)
        self.engine_var.set(f"模型：{model.get('name') or model.get('model')}")
        self._set_status(f"当前模型：{model.get('name') or model.get('model')}")

    def _on_model_select(self, _event=None) -> None:
        selection = self.model_tree.selection()
        if not selection:
            return
        model_id = selection[0]
        model = next((m for m in self.settings.get("models", []) if m.get("id") == model_id), None)
        if model is None:
            return
        self._editing_model_id = model_id
        self.m_name_var.set(model.get("name", ""))
        self.m_url_var.set(model.get("base_url", ""))
        self.m_key_var.set(model.get("api_key", ""))
        self.m_model_var.set(model.get("model", ""))

    def _new_model(self) -> None:
        self._editing_model_id = None
        selected = self.model_tree.selection()
        if selected:
            self.model_tree.selection_remove(*selected)
        self.m_name_var.set("")
        self.m_url_var.set("")
        self.m_key_var.set("")
        self.m_model_var.set("")
        self.show_key_var.set(False)
        self.key_entry.configure(show="•")

    def _model_from_editor(self) -> dict | None:
        base_url = self.m_url_var.get().strip()
        model_id = self.m_model_var.get().strip()
        if not base_url:
            messagebox.showinfo("提示", "请填写接口地址。")
            return None
        if not re.match(r"^https?://", base_url, re.I):
            messagebox.showinfo("提示", "接口地址必须以 http:// 或 https:// 开头。")
            return None
        if not model_id:
            messagebox.showinfo("提示", "请填写模型 ID。")
            return None
        name = self.m_name_var.get().strip() or model_id
        return {
            "name": name,
            "base_url": base_url,
            "api_key": self.m_key_var.get().strip(),
            "model": model_id,
        }

    def _save_model(self) -> None:
        data = self._model_from_editor()
        if data is None:
            return
        models = self.settings.get("models", [])
        if self._editing_model_id:
            model_id = self._editing_model_id
            for model in models:
                if model.get("id") == model_id:
                    model.update(data)
                    break
            else:
                data["id"] = model_id
                models.append(data)
        else:
            model_id = uuid.uuid4().hex[:10]
            data["id"] = model_id
            models.append(data)
        self.settings["models"] = models
        self.settings["model_id"] = model_id
        try:
            app_config.save_settings(self.settings)
        except OSError as exc:
            messagebox.showerror("保存失败", f"无法保存设置：{exc}")
            return
        self._editing_model_id = model_id
        self._refresh_models()
        if self.model_tree.exists(model_id):
            self.model_tree.selection_set(model_id)
        self._set_status("模型已保存")

    def _delete_model(self) -> None:
        if not self._editing_model_id:
            messagebox.showinfo("提示", "请先在列表中选择要删除的模型。")
            return
        model = next(
            (m for m in self.settings.get("models", []) if m.get("id") == self._editing_model_id), None
        )
        if model is None:
            return
        if not messagebox.askyesno("删除模型", f"确定删除模型「{model.get('name')}」？"):
            return
        self.settings["models"] = [
            m for m in self.settings.get("models", []) if m.get("id") != self._editing_model_id
        ]
        if self.settings.get("model_id") == self._editing_model_id:
            remaining = self.settings["models"]
            self.settings["model_id"] = remaining[0]["id"] if remaining else ""
        app_config.save_settings(self.settings)
        self._editing_model_id = None
        self._new_model()
        self._refresh_models()
        self._set_status("模型已删除")

    def _test_model(self) -> None:
        if self._testing_model:
            return
        data = self._model_from_editor()
        if data is None:
            return
        self._testing_model = True
        self.test_model_button.configure(state="disabled", text="测试中…")
        self._set_status("正在测试模型连接…")
        timeout = min(60, self._int_setting(self.timeout_var, 120, 10, 600))

        def work() -> None:
            ok, message = vision.test_model(data, timeout=timeout)
            self._queue.put(("model_test", ok, message))

        threading.Thread(target=work, daemon=True).start()

    def _import_json(self) -> None:
        initial = self.settings.get("last_import_dir") or str(Path.home())
        path = filedialog.askopenfilename(
            title="导入模型配置",
            initialdir=initial,
            filetypes=[("JSON 文件", "*.json"), ("所有文件", "*.*")],
        )
        if not path:
            return
        added, skipped, errors = app_config.import_models_json(
            path, self.settings.get("models", [])
        )
        self._finish_import(path, added, skipped, errors, "JSON")

    def _import_maibot(self) -> None:
        initial = self.settings.get("last_import_dir") or str(Path.home())
        path = filedialog.askopenfilename(
            title="选择 MaiBot 的 host/model_catalog.toml",
            initialdir=initial,
            filetypes=[("TOML 文件", "*.toml"), ("所有文件", "*.*")],
        )
        if not path:
            return
        added, skipped, errors = app_config.import_maibot_models(
            path, self.settings.get("models", [])
        )
        self._finish_import(path, added, skipped, errors, "MaiBot")

    def _finish_import(
        self, path: str, added: list[dict], skipped: int, errors: list[str], source: str
    ) -> None:
        if added:
            models = self.settings.get("models", []) + added
            self.settings["models"] = models
            if not self.settings.get("model_id"):
                self.settings["model_id"] = added[0]["id"]
            self.settings["last_import_dir"] = str(Path(path).parent)
            app_config.save_settings(self.settings)
            self._refresh_models()
            if self.settings.get("model_id") and self.model_tree.exists(self.settings["model_id"]):
                self.model_tree.selection_set(self.settings["model_id"])
            self._set_status(f"已从 {source} 导入 {len(added)} 个模型")
        else:
            self._set_status(f"未从 {source} 导入新模型")
        lines = [f"新增 {len(added)} 个模型，跳过 {skipped} 个。"]
        if errors:
            lines.append("")
            lines.extend(errors[:6])
            if len(errors) > 6:
                lines.append(f"……另有 {len(errors) - 6} 条提示")
        if added:
            messagebox.showinfo("导入完成", "\n".join(lines))
        else:
            messagebox.showwarning("没有导入模型", "\n".join(lines))

    def _export_json(self) -> None:
        models = self.settings.get("models", [])
        if not models:
            messagebox.showinfo("提示", "当前没有可导出的模型。")
            return
        if not messagebox.askyesno(
            "导出模型配置", "导出的 JSON 会包含 API Key 明文，是否继续？"
        ):
            return
        initial = self.settings.get("last_import_dir") or str(Path.home())
        path = filedialog.asksaveasfilename(
            title="导出模型配置",
            initialdir=initial,
            initialfile="funbox_models.json",
            defaultextension=".json",
            filetypes=[("JSON 文件", "*.json")],
        )
        if not path:
            return
        try:
            app_config.export_models_json(path, models)
        except OSError as exc:
            messagebox.showerror("导出失败", str(exc))
            return
        self.settings["last_import_dir"] = str(Path(path).parent)
        app_config.save_settings(self.settings)
        self._set_status(f"已导出 {len(models)} 个模型")

    # --------------------------------------------------------------- actions
    def _open_image(self) -> None:
        if not self._current_md5:
            return
        item = self.item_map.get(self._current_md5)
        if item is None or item.path is None:
            return
        try:
            os.startfile(str(item.path))
        except Exception as exc:
            messagebox.showerror("无法打开图片", str(exc))

    def _clear_current(self) -> None:
        if not self._current_md5:
            return
        md5 = self._current_md5
        self.results.pop(md5, None)
        self.errors.pop(md5, None)
        self.new_titles.pop(md5, None)
        self._set_new_title_entry("")
        self._update_row(md5)
        self._show_detail(md5)

    # ------------------------------------------------------------- messages
    def _poll_queue(self) -> None:
        try:
            for _ in range(200):
                message = self._queue.get_nowait()
                self._handle_message(message)
        except queue.Empty:
            pass
        self.after(80, self._poll_queue)

    def _handle_message(self, message: tuple) -> None:
        kind = message[0]
        if kind == "scan_done":
            self._handle_scan_done(message[1], message[2])
        elif kind == "scan_error":
            self._handle_scan_error(message[1], message[2])
        elif kind == "thumb":
            token, md5, image = message[1], message[2], message[3]
            if token != self._scan_token:
                return
            try:
                photo = ImageTk.PhotoImage(image)
            except Exception:
                return
            if self.tree.exists(md5):
                self._thumbs[md5] = photo
                self.tree.item(md5, image=photo)
        elif kind == "analyze_status":
            token, md5 = message[1], message[2]
            if token != self._analysis_token:
                return
            self._analyzing.add(md5)
            self._update_row(md5)
            if self._current_md5 == md5:
                self._show_detail(md5)
        elif kind == "analyze_ok":
            self._handle_analyze_ok(message[1], message[2], message[3])
        elif kind == "analyze_fail":
            self._handle_analyze_fail(message[1], message[2], message[3])
        elif kind == "analyze_skip":
            self._handle_analyze_skip(message[1], message[2])
        elif kind == "batch_done":
            self._handle_batch_done(message[1], message[2])
        elif kind == "model_test":
            self._handle_model_test(message[1], message[2])

    def _handle_model_test(self, ok: bool, message: str) -> None:
        self._testing_model = False
        self.test_model_button.configure(state="normal", text="测试连接")
        if ok:
            self._set_status("模型连接正常")
            messagebox.showinfo("模型测试", message)
        else:
            self._set_status("模型连接失败")
            messagebox.showerror("模型测试失败", message)

    def report_callback_exception(self, exc, val, tb) -> None:
        details = "".join(traceback.format_exception(exc, val, tb))
        log_path = None
        try:
            log_path = app_config.app_dir() / "error.log"
            log_path.write_text(details, encoding="utf-8")
        except OSError:
            pass
        try:
            suffix = f"\n\n详细日志：{log_path}" if log_path else ""
            messagebox.showerror("程序错误", f"{val}{suffix}")
        except Exception:
            pass

    def _minimize(self) -> None:
        if self.minimize_to_tray_var.get() and self._tray_running:
            self._hide_to_tray()
        else:
            self.iconify()

    def _tray_wanted(self) -> bool:
        return pystray is not None and (self.minimize_to_tray_var.get() or self.close_to_tray_var.get())

    def _hide_to_tray(self) -> None:
        self.withdraw()
        if self._tray_running and self._tray_icon is not None:
            try:
                self._tray_icon.notify("程序已在任务栏托盘后台运行", APP_TITLE)
            except Exception:
                pass

    def _restore_from_tray(self, _icon=None, _item=None) -> None:
        try:
            self.after(0, self._show_window)
        except tk.TclError:
            pass

    def _show_window(self) -> None:
        self.deiconify()
        self.lift()
        self.focus_force()

    def _tray_hide(self, _icon=None, _item=None) -> None:
        try:
            self.after(0, self._hide_to_tray)
        except tk.TclError:
            pass

    def _tray_analyze_all(self, _icon=None, _item=None) -> None:
        try:
            self.after(0, self._analyze_all)
        except tk.TclError:
            pass

    def _tray_stop(self, _icon=None, _item=None) -> None:
        try:
            self.after(0, self._stop_analysis)
        except tk.TclError:
            pass

    def _tray_quit(self, _icon=None, _item=None) -> None:
        try:
            self.after(0, self._quit_from_tray)
        except tk.TclError:
            pass

    def _quit_from_tray(self) -> None:
        self._tray_force_quit = True
        self._on_close()

    def _setup_tray(self) -> None:
        self._tray_icon = None
        self._tray_running = False
        self._tray_force_quit = False
        if pystray is None:
            return
        try:
            image = Image.open(resource_path("assets/icon.png")).convert("RGBA")
        except Exception:
            image = Image.new("RGBA", (64, 64), ACCENT_DK)
        menu = pystray.Menu(
            pystray.MenuItem("显示主窗口", self._restore_from_tray, default=True),
            pystray.MenuItem("隐藏到托盘", self._tray_hide),
            pystray.MenuItem("解析全部", self._tray_analyze_all),
            pystray.MenuItem("停止解析", self._tray_stop, enabled=lambda item: self._analysis_running),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出", self._tray_quit),
        )
        self._tray_icon = pystray.Icon(APP_TITLE, image, APP_TITLE, menu)

    def _on_tray_close(self) -> bool:
        """关闭时进入托盘返回 True；否则正常退出。"""
        if not (self.close_to_tray_var.get() and self._tray_running):
            return False
        if self._analysis_running and not messagebox.askyesno(
            "关闭到托盘", "解析仍在进行，确定最小化到托盘继续解析吗？"
        ):
            return False
        self._hide_to_tray()
        return True

    def _run_tray_icon(self) -> None:
        if self._tray_icon is None or self._tray_running or not self._tray_wanted():
            return
        try:
            self._tray_icon.run_detached()
            self._tray_running = True
        except Exception:
            self._tray_icon = None
            self._tray_running = False

    def _stop_tray_icon(self) -> None:
        if self._tray_icon is not None and self._tray_running:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
        self._tray_running = False

    def _on_close(self) -> None:
        if self._tray_force_quit:
            pass
        elif self._on_tray_close():
            return
        elif self._analysis_running:
            if not messagebox.askyesno("退出", "解析仍在进行，确定要退出吗？"):
                return
        self._scan_token += 1
        self._analysis_token += 1
        self._cancel.set()
        self._stop_tray_icon()
        self.destroy()


def main() -> None:
    exit_code = 0
    try:
        app = App()
        app._run_tray_icon()
        app.mainloop()
    except Exception:
        exit_code = 1
        details = traceback.format_exc()
        log_path = None
        try:
            log_path = app_config.app_dir() / "error.log"
            log_path.write_text(details, encoding="utf-8")
        except OSError:
            pass
        try:
            suffix = f"\n\n详细日志：{log_path}" if log_path else ""
            messagebox.showerror(APP_TITLE, f"程序无法启动：\n{details[-1200:]}{suffix}")
        except Exception:
            pass
    finally:
        os._exit(exit_code)


if __name__ == "__main__":
    main()
