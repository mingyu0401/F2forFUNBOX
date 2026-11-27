"""FUNBOX 表情备注助手 —— pywebview 入口。"""

from __future__ import annotations

import ctypes
import os
import sys
import threading
from pathlib import Path

import webview

try:
    import pystray
    from PIL import Image as PILImage
except ImportError:
    pystray = None

import webapi

APP_TITLE = webapi.APP_TITLE
APP_VERSION = webapi.APP_VERSION


def resource_path(relative: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / relative


def enable_high_dpi() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


class TrayController:
    """任务栏托盘图标与显隐控制。"""

    def __init__(self, api: webapi.Api, window_getter) -> None:
        self.api = api
        self._get_window = window_getter
        self.icon = None
        self.running = False

    def start(self) -> None:
        if pystray is None:
            return
        try:
            image = PILImage.open(resource_path("assets/icon.png")).convert("RGBA")
        except Exception:
            image = PILImage.new("RGBA", (64, 64), "#3f8f63")

        menu = pystray.Menu(
            pystray.MenuItem("显示主窗口", self.show_window, default=True),
            pystray.MenuItem("隐藏到托盘", self.hide_window),
            pystray.MenuItem("解析全部", self.analyze_all),
            pystray.MenuItem("停止解析", self.stop_analysis, enabled=lambda item: self.api._analysis_running),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出", self.quit_app),
        )
        self.icon = pystray.Icon(APP_TITLE, image, APP_TITLE, menu)
        thread = threading.Thread(target=self.icon.run_detached, daemon=True)
        thread.start()
        self.running = True

    def stop(self) -> None:
        if self.icon is not None and self.running:
            try:
                self.icon.stop()
            except Exception:
                pass
        self.running = False

    def _window(self):
        try:
            return self._get_window()
        except Exception:
            return None

    def show_window(self, _icon=None, _item=None) -> None:
        window = self._window()
        if window is not None:
            try:
                window.show()
            except Exception:
                pass

    def hide_window(self, _icon=None, _item=None) -> None:
        window = self._window()
        if window is not None:
            try:
                window.hide()
            except Exception:
                pass

    def analyze_all(self, _icon=None, _item=None) -> None:
        # 不能走 evaluate_js：窗口在托盘时脚本被挂起。直接调后端。
        self.api.analyze_all()

    def stop_analysis(self, _icon=None, _item=None) -> None:
        self.api.stop_analysis()

    def quit_app(self, _icon=None, _item=None) -> None:
        self.stop()
        try:
            self.api.flush_results()
        except Exception:
            pass
        window = self._window()
        if window is not None:
            try:
                window.destroy()
            except Exception:
                pass
        os._exit(0)


class CloseBridge:
    """把 pywebview 的 closing 事件转换成 隐藏到托盘 / 真退出。

    注意 pywebview 的语义：监听函数返回 False 表示「取消关闭」。
    """

    def __init__(self, api: webapi.Api, tray: TrayController):
        self.api = api
        self.tray = tray
        self.force_quit = False
        self.window = None

    def should_hide(self) -> bool:
        if self.force_quit:
            return True  # 允许关闭
        if self.api._settings.get("close_to_tray") and self.tray.running:
            # 取消关闭，稍后隐藏到托盘（不能在 FormClosing 里同步 Hide）
            threading.Timer(0.05, self._hide).start()
            return False  # 取消关闭
        # 没开托盘又要关窗：正在解析时先问一次，别把进度误丢了
        if self.api._analysis_running:
            threading.Timer(0.05, self._ask_close).start()
            return False
        return True  # 未开启关闭到托盘：正常退出

    def _hide(self) -> None:
        try:
            if self.window is not None:
                self.window.hide()
        except Exception:
            pass

    def _ask_close(self) -> None:
        """让页面弹确认框；用户确认后走 quit_app 真正退出。"""
        window = self.window
        if window is None:
            return
        try:
            window.evaluate_js("window.__confirmClose && window.__confirmClose()")
        except Exception:
            self.force_quit = True
            self.tray.quit_app()


def main() -> None:
    enable_high_dpi()
    api = webapi.Api()
    tray = TrayController(api, lambda: window)
    bridge = CloseBridge(api, tray)
    window = webview.create_window(
        APP_TITLE,
        str(resource_path("web/index.html")),
        js_api=api,
        width=1380,
        height=900,
        min_size=(1180, 700),
        background_color="#1e2022",
    )

    api.on_quit = lambda: setattr(bridge, "force_quit", True)
    bridge.window = window

    window.events.closing += bridge.should_hide
    window.events.closed += tray.stop

    tray.start()

    webview.start(debug=False, gui="edgechromium" if sys.platform == "win32" else None)
    # webview 事件循环结束后确保进程完全退出（托盘是 daemon 线程）
    try:
        api.flush_results()
    except Exception:
        pass
    os._exit(0)


if __name__ == "__main__":
    main()
