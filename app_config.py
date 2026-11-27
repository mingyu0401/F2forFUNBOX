"""应用设置与模型配置的本地持久化。"""

from __future__ import annotations

import json
import os
import tomllib
import uuid
from pathlib import Path

APP_NAME = "FUNBOXStickerTagger"


def app_dir() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    path = Path(base) / APP_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def _settings_path() -> Path:
    return app_dir() / "settings.json"


def results_path() -> Path:
    """解析结果缓存（按 Sticker 目录分开存）。"""
    return app_dir() / "results.json"


def load_results() -> dict:
    path = results_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_results(results: dict) -> None:
    path = results_path()
    try:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(results, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def default_settings() -> dict:
    return {
        "sticker_root": "",
        "model_id": "",
        "separator": "+",
        "concurrency": 3,
        "timeout": 120,
        "image_max_side": 1568,
        "skip_existing": False,
        "minimize_to_tray": False,
        "close_to_tray": False,
        "prompt": "",
        "models": [],
        "last_import_dir": "",
        "col_widths": {},
        "pack_filters": {},
    }


def _clamp_int(value, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _normalize_model(entry: dict) -> dict | None:
    if not isinstance(entry, dict):
        return None
    base_url = str(entry.get("base_url") or "").strip()
    model_id = str(entry.get("model") or "").strip()
    if not base_url or not model_id:
        return None
    name = str(entry.get("name") or model_id).strip() or model_id
    return {
        "id": str(entry.get("id") or uuid.uuid4().hex[:10]),
        "name": name,
        "base_url": base_url,
        "api_key": str(entry.get("api_key") or "").strip(),
        "model": model_id,
        "reasoning": str(entry.get("reasoning") or "").strip(),
        "context": _clamp_int(entry.get("context"), 0, 0, 2000000),
    }


def load_settings() -> dict:
    settings = default_settings()
    path = _settings_path()
    if not path.is_file():
        return settings
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return settings
    if not isinstance(data, dict):
        return settings
    for key in ("sticker_root", "model_id", "separator", "last_import_dir", "prompt"):
        if isinstance(data.get(key), str):
            settings[key] = data[key]
    settings["concurrency"] = _clamp_int(data.get("concurrency"), 3, 1, 10)
    settings["timeout"] = _clamp_int(data.get("timeout"), 120, 10, 600)
    settings["image_max_side"] = _clamp_int(data.get("image_max_side"), 1568, 512, 4096)
    settings["skip_existing"] = bool(data.get("skip_existing", False))
    settings["minimize_to_tray"] = bool(data.get("minimize_to_tray", False))
    settings["close_to_tray"] = bool(data.get("close_to_tray", False))
    widths = data.get("col_widths")
    if isinstance(widths, dict):
        settings["col_widths"] = {
            str(k): _clamp_int(v, 0, 0, 4000) for k, v in widths.items() if _clamp_int(v, 0, 0, 4000) > 0
        }
    filters = data.get("pack_filters")
    if isinstance(filters, dict):
        settings["pack_filters"] = {
            str(k): [str(n) for n in v]
            for k, v in filters.items()
            if isinstance(v, list)
        }
    models = []
    if isinstance(data.get("models"), list):
        for entry in data["models"]:
            model = _normalize_model(entry)
            if model:
                models.append(model)
    settings["models"] = models
    return settings


def save_settings(settings: dict) -> None:
    path = _settings_path()
    tmp = path.with_name(path.name + ".tmp")
    payload = json.dumps(settings, ensure_ascii=False, indent=2)
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, path)


def _dedupe_key(model: dict) -> tuple[str, str]:
    return (str(model.get("base_url") or "").strip().rstrip("/").lower(), str(model.get("model") or "").strip().lower())


def import_models_json(path: str | Path, existing: list[dict]) -> tuple[list[dict], int, list[str]]:
    """从 JSON 导入模型，返回 (新增模型, 跳过数量, 错误列表)。"""
    source = Path(path)
    try:
        data = json.loads(source.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        return [], 0, [f"无法读取模型配置：{exc}"]
    entries = data.get("models") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        return [], 0, ["JSON 中未找到 models 数组。"]
    existing_keys = {_dedupe_key(model) for model in existing}
    added: list[dict] = []
    skipped = 0
    errors: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            skipped += 1
            continue
        normalized = _normalize_model(
            {
                "name": entry.get("name"),
                "base_url": entry.get("base_url") or entry.get("baseUrl") or entry.get("url"),
                "api_key": entry.get("api_key") or entry.get("apiKey") or entry.get("key"),
                "model": entry.get("model") or entry.get("model_id") or entry.get("modelId"),
            }
        )
        if not normalized:
            skipped += 1
            errors.append("有模型条目缺少接口地址或模型 ID。")
            continue
        key = _dedupe_key(normalized)
        if key in existing_keys:
            skipped += 1
            continue
        existing_keys.add(key)
        added.append(normalized)
    return added, skipped, errors


def import_maibot_models(
    path: str | Path, existing: list[dict]
) -> tuple[list[dict], int, list[str]]:
    """从 MaiBot 的 host/model_catalog.toml 导入可用的视觉模型。"""
    source = Path(path)
    try:
        raw = source.read_bytes()
        if raw.startswith(b"\xef\xbb\xbf"):
            raw = raw[3:]
        catalog = tomllib.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        return [], 0, [f"无法读取 MaiBot 模型目录：{exc}"]
    providers_raw = catalog.get("api_providers")
    models_raw = catalog.get("models")
    if not isinstance(providers_raw, list) or not isinstance(models_raw, list):
        return [], 0, ["该文件不是 MaiBot 的 model_catalog.toml（缺少 api_providers/models）。"]

    providers: dict[str, dict] = {}
    for provider in providers_raw:
        if isinstance(provider, dict) and provider.get("name"):
            providers[str(provider["name"])] = provider

    existing_keys = {_dedupe_key(model) for model in existing}
    added: list[dict] = []
    skipped = 0
    errors: list[str] = []
    for entry in models_raw:
        if not isinstance(entry, dict):
            skipped += 1
            continue
        if entry.get("model_type") != "llm" or not entry.get("visual"):
            skipped += 1
            continue
        provider = providers.get(str(entry.get("api_provider") or ""))
        if not provider:
            skipped += 1
            errors.append(f"模型 {entry.get('model_identifier') or entry.get('name')} 找不到对应 API 提供方。")
            continue
        client_type = str(provider.get("client_type") or "openai").strip().lower()
        if client_type not in ("openai", "openai_compatible", ""):
            skipped += 1
            errors.append(
                f"模型 {entry.get('model_identifier') or entry.get('name')} 使用 {client_type} 协议，暂不支持。"
            )
            continue
        model_id = str(entry.get("model_identifier") or entry.get("name") or "").strip()
        base_url = str(provider.get("base_url") or "").strip()
        if not model_id or not base_url:
            skipped += 1
            continue
        display_name = str(entry.get("name") or model_id).strip() or model_id
        provider_name = str(provider.get("name") or "").strip()
        if provider_name:
            display_name = f"{display_name} · {provider_name}"
        normalized = _normalize_model(
            {
                "name": display_name,
                "base_url": base_url,
                "api_key": provider.get("api_key") or "",
                "model": model_id,
            }
        )
        if not normalized:
            skipped += 1
            continue
        key = _dedupe_key(normalized)
        if key in existing_keys:
            skipped += 1
            continue
        existing_keys.add(key)
        added.append(normalized)
    return added, skipped, errors


def export_models_json(path: str | Path, models: list[dict]) -> None:
    payload = {
        "models": [
            {
                "name": model.get("name", ""),
                "base_url": model.get("base_url", ""),
                "api_key": model.get("api_key", ""),
                "model": model.get("model", ""),
            }
            for model in models
        ]
    }
    Path(path).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
