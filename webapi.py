"""pywebview 后端：把前端 JS 调用桥接到扫描 / 解析 / 写回逻辑。"""

from __future__ import annotations

import base64
import json
import os
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any, Callable

import app_config
import funbox_core
import vision

APP_TITLE = "FUNBOX 表情备注助手"
APP_VERSION = "2.2.0"

MAX_ITEMS_PER_EVENT = 50


class Api:
    """暴露给 window.pywebview.api 的后端对象。"""

    def __init__(self) -> None:
        self._window = None
        self._settings = app_config.load_settings()
        self._lock = threading.Lock()
        self._scan_thread: threading.Thread | None = None
        self._scan_seq = 0
        self._analysis_seq = 0
        self._cancel = threading.Event()
        self._analysis_running = False
        self._last_scan: funbox_core.ScanResult | None = None
        self._thumb_seq = 0
        self._batch_total = 0
        self._events: list[dict] = []
        self._events_lock = threading.Lock()
        self._results: dict[str, dict] = app_config.load_results()
        self._results_lock = threading.Lock()
        self.on_settings_changed: Callable[[], None] | None = None
        self.on_quit: Callable[[], None] | None = None

    # ------------------------------------------------------------- plumbing
    def attach(self, window) -> None:
        self._window = window

    @staticmethod
    def _item_dict(item: funbox_core.StickerItem) -> dict:
        return {
            "md5": item.md5,
            "packs": "、".join(item.pack_names),
            "current_title": item.current_title,
            "has_file": item.path is not None,
        }

    def _thumb_b64(self, path: Path | None) -> str | None:
        if path is None:
            return None
        try:
            from PIL import Image, ImageOps

            with Image.open(path) as image:
                image.seek(0)
                image = ImageOps.exif_transpose(image)
                if image.mode in ("RGBA", "LA", "P"):
                    image = image.convert("RGBA")
                    bg = Image.new("RGB", image.size, (31, 33, 35))
                    bg.paste(image, mask=image.getchannel("A"))
                    image = bg
                else:
                    image = image.convert("RGB")
                image.thumbnail((72, 72))
                from io import BytesIO

                buf = BytesIO()
                image.save(buf, format="JPEG", quality=80)
                return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
        except Exception:
            return None

    def _preview_b64(self, path: Path | None, max_side: int = 420) -> str | None:
        if path is None:
            return None
        try:
            from PIL import Image, ImageOps
            from io import BytesIO

            with Image.open(path) as image:
                fmt = (image.format or "?").upper()
                try:
                    frames = int(getattr(image, "n_frames", 1))
                except Exception:
                    frames = 1
                image.seek(0)
                if frames <= 1:
                    image = ImageOps.exif_transpose(image)
                if image.mode in ("RGBA", "LA", "P"):
                    image = image.convert("RGBA")
                    bg = Image.new("RGB", image.size, (30, 32, 34))
                    bg.paste(image, mask=image.getchannel("A"))
                    image = bg
                else:
                    image = image.convert("RGB")
                image.thumbnail((max_side, max_side))
                buf = BytesIO()
                image.save(buf, format="JPEG", quality=85)
                return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
        except Exception:
            return None

    def _settings_snapshot(self) -> dict:
        s = self._settings
        active = next((m for m in s.get("models", []) if m.get("id") == s.get("model_id")), None)
        return {
            "sticker_root": s.get("sticker_root", ""),
            "separator": s.get("separator", "+"),
            "concurrency": s.get("concurrency", 3),
            "timeout": s.get("timeout", 120),
            "image_max_side": s.get("image_max_side", 1568),
            "skip_existing": bool(s.get("skip_existing", False)),
            "minimize_to_tray": bool(s.get("minimize_to_tray", False)),
            "close_to_tray": bool(s.get("close_to_tray", False)),
            "models": [
                {
                    "id": m.get("id", ""),
                    "name": m.get("name", ""),
                    "base_url": m.get("base_url", ""),
                    "api_key": m.get("api_key", ""),
                    "model": m.get("model", ""),
                    "reasoning": m.get("reasoning", ""),
                    "context": m.get("context", 0),
                }
                for m in s.get("models", [])
            ],
            "active_model_id": s.get("model_id", ""),
            "active_model_name": (active or {}).get("name", ""),
        }

    def _save(self) -> None:
        try:
            app_config.save_settings(self._settings)
        except OSError:
            pass
        if self.on_settings_changed is not None:
            self.on_settings_changed()

    # ---------------------------------------------------------------- scan
    def scan(self, root: str) -> dict:
        self._scan_seq += 1
        seq = self._scan_seq
        self._thumb_seq = seq
        try:
            result = funbox_core.scan_sticker_folder(root)
        except funbox_core.FunboxError as exc:
            return {"ok": False, "error": str(exc), "seq": seq}
        self._last_scan = result
        self._settings["sticker_root"] = str(root)
        self._save()
        items = [self._item_dict(item) for item in result.items]
        # 缩略图分批推送，避免一次返回过大 JSON
        thumbs: dict[str, str | None] = {}
        for item in result.items:
            thumbs[item.md5] = self._thumb_b64(item.path)
        with self._results_lock:
            cached = dict(self._results.get(self._results_key(), {}))
        return {
            "ok": True,
            "seq": seq,
            "root": str(result.root),
            "items": items,
            "thumbs": thumbs,
            "cached": cached,
            "warnings": result.warnings,
            "missing_files": result.missing_files,
            "orphan_files": result.orphan_files,
        }

    def _results_key(self) -> str:
        return str(self._last_scan.root).lower() if self._last_scan else ""

    def _remember(self, md5: str, data: dict) -> None:
        """把解析结果写进内存缓存并落盘，重开程序仍可恢复。"""
        key = self._results_key()
        if not key:
            return
        with self._results_lock:
            bucket = self._results.setdefault(key, {})
            bucket[md5] = data
            app_config.save_results(self._results)

    def cached_results(self) -> dict:
        """返回当前 Sticker 目录下已缓存（解析过）的结果。"""
        key = self._results_key()
        with self._results_lock:
            return {"ok": True, "results": dict(self._results.get(key, {}))}

    def clear_cached(self, md5: str) -> dict:
        key = self._results_key()
        with self._results_lock:
            bucket = self._results.get(key)
            if bucket and md5 in bucket:
                bucket.pop(md5, None)
                app_config.save_results(self._results)
        return {"ok": True}

    # ------------------------------------------------------------- preview
    def preview(self, md5: str) -> dict:
        item = self._find_item(md5)
        if item is None:
            return {"ok": False, "error": "没有找到该表情包，请先扫描。"}
        path = item.path
        meta = {"format": "", "frames": 1, "width": 0, "height": 0}
        if path is not None:
            try:
                from PIL import Image

                with Image.open(path) as image:
                    meta["format"] = (image.format or "?").upper()
                    meta["frames"] = int(getattr(image, "n_frames", 1))
                    meta["width"], meta["height"] = image.size
            except Exception:
                pass
        return {
            "ok": True,
            "md5": md5,
            "image": self._preview_b64(path),
            "path": str(path) if path else "",
            **meta,
        }

    def open_image(self, md5: str) -> dict:
        item = self._find_item(md5)
        if item is None or item.path is None:
            return {"ok": False, "error": "该表情包缺少图片文件。"}
        try:
            os.startfile(str(item.path))  # noqa: S606
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def _find_item(self, md5: str) -> funbox_core.StickerItem | None:
        if self._last_scan is None:
            return None
        md5 = md5.strip().upper()
        return next((item for item in self._last_scan.items if item.md5 == md5), None)

    # ------------------------------------------------------------ analysis
    def analyze(self, md5_list: list[str]) -> dict:
        if self._analysis_running:
            return {"ok": False, "error": "已有解析任务在进行。"}
        model = self._active_model()
        if model is None:
            return {"ok": False, "error": "尚未配置视觉模型。"}
        items = []
        if self._last_scan is not None:
            wanted = {str(m).strip().upper() for m in md5_list}
            items = [item for item in self._last_scan.items if item.md5 in wanted and item.path]
        if not items:
            return {"ok": False, "error": "没有可解析的图片文件。"}

        self._analysis_seq += 1
        token = self._analysis_seq
        self._cancel.clear()
        with self._events_lock:
            self._events = []
        self._analysis_running = True
        snapshot = dict(model)
        separator = str(self._settings.get("separator", "+"))
        timeout = int(self._settings.get("timeout", 120))
        max_side = int(self._settings.get("image_max_side", 1568))
        concurrency = max(1, int(self._settings.get("concurrency", 3)))
        tasks = [(item.md5, item.path) for item in items]
        pending: list = list(tasks)
        self._batch_total = len(tasks)

        def worker(md5: str, path: Path) -> None:
            if self._cancel.is_set():
                self._push("analyze_skip", token=token, md5=md5)
                return
            self._push("analyze_start", token=token, md5=md5)
            try:
                result = vision.analyze_sticker(
                    snapshot, path, timeout=timeout, max_side=max_side, separator=separator
                )
            except Exception as exc:
                self._push("analyze_fail", token=token, md5=md5, error=str(exc))
                return
            payload = {
                "title": result.title,
                "text": result.text,
                "summarize": result.summarize,
                "expression": result.expression,
                "raw": result.raw,
                "animated": result.is_animated,
                "frames": result.frame_count,
            }
            self._remember(md5, payload)
            self._push("analyze_ok", token=token, md5=md5, **payload)

        def manager() -> None:
            running: set = set()
            try:
                with ThreadPoolExecutor(max_workers=concurrency) as executor:
                    while (pending and not self._cancel.is_set()) or running:
                        while pending and not self._cancel.is_set() and len(running) < concurrency:
                            md5, path = pending.pop(0)
                            running.add(executor.submit(worker, md5, path))
                        if not running:
                            break
                        _done, not_done = wait(running, timeout=0.2, return_when=FIRST_COMPLETED)
                        running = set(not_done)
                    if self._cancel.is_set():
                        for md5, _path in pending:
                            self._push("analyze_skip", token=token, md5=md5)
                        pending.clear()
            finally:
                self._analysis_running = False
                self._push("batch_done", token=token, cancelled=self._cancel.is_set())

        threading.Thread(target=manager, daemon=True).start()
        return {"ok": True, "token": token, "total": len(tasks)}

    def stop_analysis(self) -> dict:
        if self._analysis_running:
            self._cancel.set()
        return {"ok": True}

    def analyze_all(self) -> dict:
        """托盘菜单用：解析全部有图片的表情包，不依赖窗口 JS。"""
        if self._last_scan is None:
            root = str(self._settings.get("sticker_root") or "")
            if not root:
                return {"ok": False, "error": "请先选择 Sticker 文件夹。"}
            scanned = self.scan(root)
            if not scanned.get("ok"):
                return {"ok": False, "error": scanned.get("error", "扫描失败")}
        return self.analyze([item.md5 for item in self._last_scan.items])

    def analysis_running(self) -> dict:
        return {"ok": True, "running": self._analysis_running}

    def _push(self, event: str, **payload) -> None:
        """把解析进度写入事件队列，由前端轮询取走。

        不能直接 evaluate_js：窗口收进托盘后 WebView2 会挂起脚本执行，
        在后台线程调用 evaluate_js 会一直等回调，把解析线程全部卡死。
        """
        data = {"event": event, **payload}
        with self._events_lock:
            self._events.append(data)

    def poll_events(self) -> dict:
        """前端轮询：取走自上次调用以来的所有事件。"""
        with self._events_lock:
            events = self._events
            self._events = []
        return {
            "ok": True,
            "events": events,
            "running": self._analysis_running,
            "cancel": self._cancel.is_set(),
            "total": self._batch_total,
        }

    def _active_model(self) -> dict | None:
        for model in self._settings.get("models", []):
            if model.get("id") == self._settings.get("model_id"):
                return model
        return None

    # ---------------------------------------------------------------- write
    def apply_titles(self, titles: dict[str, str]) -> dict:
        if self._last_scan is None:
            return {"ok": False, "error": "请先扫描 Sticker 文件夹。"}
        try:
            result = funbox_core.apply_titles(
                self._last_scan.root, titles, skip_existing=bool(self._settings.get("skip_existing", False))
            )
        except funbox_core.FunboxError as exc:
            return {"ok": False, "error": str(exc)}
        message = f"已写入 {result.updated_entries} 条备注（{result.changed_files} 个文件）"
        if result.skipped_existing:
            message += f"，跳过已有备注 {result.skipped_existing} 条"
        if result.errors:
            message += f"，{len(result.errors)} 个错误"
        return {
            "ok": True,
            "message": message,
            "errors": result.errors,
            "backup_dir": str(result.backup_dir) if result.backup_dir else "",
        }

    def rescan_current(self) -> dict:
        if self._last_scan is None:
            return {"ok": False, "error": "尚未扫描。"}
        root = str(self._last_scan.root)
        return self.scan(root)

    # ------------------------------------------------------------- settings
    def get_settings(self) -> dict:
        return {"ok": True, "settings": self._settings_snapshot()}

    def save_preferences(
        self,
        separator: str,
        concurrency: int,
        timeout: int,
        image_max_side: int,
        skip_existing: bool,
        minimize_to_tray: bool,
        close_to_tray: bool,
    ) -> dict:
        with self._lock:
            self._settings["separator"] = separator or "+"
            self._settings["concurrency"] = max(1, min(10, int(concurrency)))
            self._settings["timeout"] = max(10, min(600, int(timeout)))
            self._settings["image_max_side"] = max(512, min(4096, int(image_max_side)))
            self._settings["skip_existing"] = bool(skip_existing)
            self._settings["minimize_to_tray"] = bool(minimize_to_tray)
            self._settings["close_to_tray"] = bool(close_to_tray)
            self._save()
        return {"ok": True, "settings": self._settings_snapshot()}

    def set_active_model(self, model_id: str) -> dict:
        with self._lock:
            self._settings["model_id"] = str(model_id)
            self._save()
        return {"ok": True, "settings": self._settings_snapshot()}

    def save_model(
        self,
        model_id: str,
        name: str,
        base_url: str,
        api_key: str,
        model: str,
        reasoning: str = "",
        context: int = 0,
    ) -> dict:
        base_url = (base_url or "").strip()
        model_id_value = (model or "").strip()
        if not base_url or not model_id_value:
            return {"ok": False, "error": "接口地址和模型 ID 不能为空。"}
        reasoning = (reasoning or "").strip()
        context = max(0, int(context or 0))
        with self._lock:
            models = self._settings.setdefault("models", [])
            display = (name or "").strip() or model_id_value
            if model_id:
                target = next((m for m in models if m.get("id") == model_id), None)
                if target is None:
                    return {"ok": False, "error": "要编辑的模型不存在。"}
                target.update(
                    {
                        "name": display,
                        "base_url": base_url,
                        "api_key": api_key.strip(),
                        "model": model_id_value,
                        "reasoning": reasoning,
                        "context": context,
                    }
                )
                saved_id = model_id
            else:
                saved_id = uuid.uuid4().hex[:10]
                models.append(
                    {
                        "id": saved_id,
                        "name": display,
                        "base_url": base_url,
                        "api_key": api_key.strip(),
                        "model": model_id_value,
                        "reasoning": reasoning,
                        "context": context,
                    }
                )
                self._settings["model_id"] = saved_id
            self._save()
        return {"ok": True, "id": saved_id, "settings": self._settings_snapshot()}

    def delete_model(self, model_id: str) -> dict:
        with self._lock:
            models = self._settings.get("models", [])
            remaining = [m for m in models if m.get("id") != model_id]
            if len(remaining) == len(models):
                return {"ok": False, "error": "模型不存在。"}
            self._settings["models"] = remaining
            if self._settings.get("model_id") == model_id:
                self._settings["model_id"] = remaining[0]["id"] if remaining else ""
            self._save()
        return {"ok": True, "settings": self._settings_snapshot()}

    def test_model(
        self, base_url: str, api_key: str, model: str
    ) -> dict:
        ok, message = vision.test_model(
            {"base_url": base_url, "api_key": api_key, "model": model},
            timeout=60,
        )
        return {"ok": ok, "message": message}

    def model_capabilities(self, base_url: str, api_key: str, model: str) -> dict:
        """查询模型的思考档位与上下文上限，用于给出推荐值。"""
        import requests

        url = (base_url or "").strip().rstrip("/")
        if not url:
            return {"ok": False, "error": "接口地址为空。"}
        if not url.lower().endswith("/v1"):
            models_url = url + "/v1/models"
        else:
            models_url = url + "/models"
        headers = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        try:
            resp = requests.get(models_url, headers=headers, timeout=(10, 30))
        except requests.RequestException as exc:
            return {"ok": False, "error": f"无法连接：{exc}"}
        if resp.status_code >= 400:
            return {"ok": False, "error": f"接口返回 HTTP {resp.status_code}"}
        try:
            data = resp.json()
        except ValueError:
            return {"ok": False, "error": "接口返回的不是 JSON。"}
        entries = data.get("data") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            return {"ok": False, "error": "接口没有返回模型列表。"}
        wanted = (model or "").strip().lower()
        entry = next(
            (e for e in entries if isinstance(e, dict) and str(e.get("id", "")).strip().lower() == wanted),
            None,
        )
        if entry is None:
            return {"ok": False, "error": "接口模型列表里没有该模型 ID。"}
        levels = [
            str(item.get("effort") or "").strip()
            for item in (entry.get("supported_reasoning_levels") or [])
            if isinstance(item, dict) and item.get("effort")
        ]
        if not levels:
            levels = [str(x) for x in (entry.get("reasoning_levels") or []) if x]
        return {
            "ok": True,
            "supports_reasoning": bool(entry.get("reasoning")),
            "levels": levels,
            "context": int(entry.get("context_length") or entry.get("context_window") or 0),
            "max_output": int(entry.get("max_output_tokens") or 0),
        }

    def import_models_json(self) -> dict:
        import tkinter.filedialog as fd

        path = fd.askopenfilename(
            title="导入模型 JSON",
            filetypes=[("JSON 文件", "*.json"), ("所有文件", "*.*")],
        )
        if not path:
            return {"ok": False, "cancelled": True}
        added, skipped, errors = app_config.import_models_json(path, self._settings.get("models", []))
        with self._lock:
            self._settings.setdefault("models", []).extend(added)
            if added and not self._settings.get("model_id"):
                self._settings["model_id"] = added[0]["id"]
            self._save()
        return {"ok": True, "added": len(added), "skipped": skipped, "errors": errors,
                "settings": self._settings_snapshot()}

    def import_maibot_models(self) -> dict:
        import tkinter.filedialog as fd

        path = fd.askopenfilename(
            title="选择 MaiBot 的 model_catalog.toml",
            filetypes=[("TOML 文件", "*.toml"), ("所有文件", "*.*")],
        )
        if not path:
            return {"ok": False, "cancelled": True}
        added, skipped, errors = app_config.import_maibot_models(path, self._settings.get("models", []))
        with self._lock:
            self._settings.setdefault("models", []).extend(added)
            if added and not self._settings.get("model_id"):
                self._settings["model_id"] = added[0]["id"]
            self._save()
        return {"ok": True, "added": len(added), "skipped": skipped, "errors": errors,
                "settings": self._settings_snapshot()}

    def export_models_json(self) -> dict:
        import tkinter.filedialog as fd

        path = fd.asksaveasfilename(
            title="导出模型 JSON",
            defaultextension=".json",
            filetypes=[("JSON 文件", "*.json")],
            initialfile="funbox_models.json",
        )
        if not path:
            return {"ok": False, "cancelled": True}
        try:
            app_config.export_models_json(path, self._settings.get("models", []))
        except OSError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "path": path}

    def choose_folder(self) -> dict:
        import tkinter.filedialog as fd

        initial = self._settings.get("sticker_root") or os.path.expanduser("~")
        chosen = fd.askdirectory(title="选择 FUNBOX 的 Sticker 文件夹", initialdir=initial)
        return {"ok": bool(chosen), "path": chosen}

    def open_config_dir(self) -> dict:
        if self._last_scan is None:
            return {"ok": False, "error": "请先扫描 Sticker 文件夹。"}
        try:
            os.startfile(str(self._last_scan.config_dir))  # noqa: S606
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # ---------------------------------------------------------------- tray
    def hide_window(self) -> dict:
        if self._window is not None:
            try:
                self._window.hide()
            except Exception:
                pass
        return {"ok": True}

    def quit_app(self) -> dict:
        if self.on_quit is not None:
            self.on_quit()
        return {"ok": True}
