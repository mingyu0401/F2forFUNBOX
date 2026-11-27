"""FUNBOX 表情包目录扫描与 Config 写入。"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

MD5_RE = re.compile(r"^[0-9A-F]{32}$")


class FunboxError(Exception):
    """FUNBOX 目录或配置文件错误。"""


@dataclass
class StickerItem:
    md5: str
    path: Path | None
    mtime: float = 0.0
    size: int = 0
    titles: dict[str, str] = field(default_factory=dict)
    pack_ids: list[str] = field(default_factory=list)
    pack_names: list[str] = field(default_factory=list)

    @property
    def current_title(self) -> str:
        seen: list[str] = []
        for value in self.titles.values():
            value = (value or "").strip()
            if value and value not in seen:
                seen.append(value)
        return " / ".join(seen)

    def fully_titled(self, title: str) -> bool:
        title = (title or "").strip()
        return bool(title) and all((value or "").strip() == title for value in self.titles.values())


@dataclass
class ScanResult:
    root: Path
    config_dir: Path
    storage_dir: Path
    pack_files: list[Path]
    items: list[StickerItem]
    warnings: list[str] = field(default_factory=list)
    missing_files: int = 0
    orphan_files: int = 0


@dataclass
class ApplyResult:
    updated_entries: int = 0
    changed_files: int = 0
    skipped_existing: int = 0
    backups: list[Path] = field(default_factory=list)
    backup_dir: Path | None = None
    errors: list[str] = field(default_factory=list)


def locate_dirs(root: str | Path) -> tuple[Path, Path]:
    """返回 (Config 目录, Storage 目录)。"""
    root = Path(root)
    if not root.is_dir():
        raise FunboxError(f"文件夹不存在：{root}")
    config_dir = next((root / n for n in ("Config", "config") if (root / n).is_dir()), None)
    storage_dir = next((root / n for n in ("Storage", "storage") if (root / n).is_dir()), None)
    if config_dir is None or storage_dir is None:
        raise FunboxError("所选文件夹中缺少 Config 或 Storage 目录，请选择 Sticker 文件夹。")
    return config_dir, storage_dir


def resolve_sticker_root(path: str | Path) -> tuple[Path | None, str]:
    """判断用户选的目录是不是 Sticker 这一层，返回 (可用的根目录, 提示)。

    - 选对了：原样返回，提示为空。
    - 选到了 Sticker 的上一级（或更上层）：向下找唯一的 Sticker 目录，自动纠正并给出提示。
    - 选到了 Sticker/Config 或 Storage 这类子目录：回到上一级。
    - 都不符合：返回 None 和错误说明。
    """
    root = Path(path)
    if not root.is_dir():
        return None, f"文件夹不存在：{root}"

    def has_parts(p: Path) -> bool:
        return (p / "Config").is_dir() and (p / "Storage").is_dir()

    if has_parts(root):
        return root, ""

    # 选到了 Config / Storage 子目录：退回到 Sticker 这一层
    if root.name.lower() in ("config", "storage") and has_parts(root.parent):
        return root.parent, f"你选的是 {root.name} 子目录，已自动改为上一级的 Sticker 文件夹。"

    # 选到了 Sticker 的上级：向下找 Sticker
    for candidate in sorted(root.iterdir()):
        if candidate.is_dir() and candidate.name.lower() == "sticker" and has_parts(candidate):
            return candidate, f"你选的是 Sticker 的上一级，已自动改为 {candidate}。"

    # 再往下一层找（例如选了 Android/data 这种层级）
    for candidate in sorted(root.iterdir()):
        if not candidate.is_dir():
            continue
        for sub in sorted(candidate.iterdir()):
            if sub.is_dir() and sub.name.lower() == "sticker" and has_parts(sub):
                return sub, f"已自动找到 {sub}。"

    if root.name.lower() == "sticker":
        return None, (
            "这个 Sticker 文件夹里缺少 Config 或 Storage，"
            "可能还没在手机里打开过 FUNBOX，或者选错了目录。"
        )
    return None, (
        "这里不是 FUNBOX 的 Sticker 文件夹。\n"
        "请选择包含 Config 和 Storage 两个子目录的 Sticker 目录，"
        "例如 …\\Android\\data\\<QQ包名>\\files\\Sticker。"
    )


def _read_json(path: Path) -> tuple[dict, bytes]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise FunboxError(f"无法读取 {path.name}：{exc}") from exc
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FunboxError(f"{path.name} 不是有效的 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise FunboxError(f"{path.name} 的根节点不是 JSON 对象")
    return data, raw


def _pack_config_files(config_dir: Path) -> list[Path]:
    files = []
    for p in sorted(config_dir.iterdir(), key=lambda x: x.name.lower()):
        if not p.is_file() or not p.name.startswith("p_"):
            continue
        if p.name.endswith((".bak", ".tmp")):
            continue
        files.append(p)
    return files


def _load_pack_names(config_dir: Path, warnings: list[str]) -> dict[str, str]:
    manifest = config_dir / "packs"
    if not manifest.is_file():
        return {}
    try:
        data, _ = _read_json(manifest)
    except FunboxError as exc:
        warnings.append(f"{exc}，包名将显示为 ID。")
        return {}
    names: dict[str, str] = {}
    entries = data.get("list")
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            pack_id = str(entry.get("id") or "").strip()
            if pack_id:
                names[pack_id] = str(entry.get("name") or pack_id).strip() or pack_id
    return names


def scan_sticker_folder(root: str | Path) -> ScanResult:
    config_dir, storage_dir = locate_dirs(root)
    warnings: list[str] = []
    pack_names = _load_pack_names(config_dir, warnings)

    storage_map: dict[str, Path] = {}
    other_files = 0
    for path in storage_dir.rglob("*"):
        if not path.is_file():
            continue
        key = path.name.upper()
        if MD5_RE.fullmatch(key):
            storage_map.setdefault(key, path)
        else:
            other_files += 1

    items: dict[str, StickerItem] = {}
    order: list[str] = []
    configured_md5: set[str] = set()
    pack_files = _pack_config_files(config_dir)

    for pack_file in pack_files:
        try:
            data, _ = _read_json(pack_file)
        except FunboxError as exc:
            warnings.append(str(exc))
            continue
        entries = data.get("list")
        if not isinstance(entries, list):
            warnings.append(f"{pack_file.name} 中缺少 list 数组，已跳过。")
            continue
        fallback_pack_id = pack_file.name[2:]
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            md5 = str(entry.get("md5") or "").strip().upper()
            if not md5:
                continue
            pack_id = str(entry.get("from") or fallback_pack_id).strip() or fallback_pack_id
            item = items.get(md5)
            if item is None:
                path = storage_map.get(md5)
                mtime = 0.0
                size = 0
                if path is not None:
                    try:
                        stat = path.stat()
                        mtime = stat.st_mtime
                        size = stat.st_size
                    except OSError:
                        pass
                item = StickerItem(md5=md5, path=path, mtime=mtime, size=size)
                items[md5] = item
                order.append(md5)
            if pack_id not in item.pack_ids:
                item.pack_ids.append(pack_id)
                pack_name = pack_names.get(pack_id, pack_id)
                if pack_name not in item.pack_names:
                    item.pack_names.append(pack_name)
            title = str(entry.get("custom_title") or "").strip()
            if pack_id not in item.titles or title:
                item.titles[pack_id] = title
            configured_md5.add(md5)

    result_items = [items[md5] for md5 in order]
    missing = sum(1 for item in result_items if item.path is None)
    orphan = len(set(storage_map) - configured_md5) + other_files
    if missing:
        warnings.append(f"有 {missing} 个 Config 条目在 Storage 中找不到对应图片。")
    if orphan:
        warnings.append(f"Storage 中有 {orphan} 个文件未出现在任何表情包配置中。")

    return ScanResult(
        root=Path(root),
        config_dir=config_dir,
        storage_dir=storage_dir,
        pack_files=pack_files,
        items=result_items,
        warnings=warnings,
        missing_files=missing,
        orphan_files=orphan,
    )


def apply_titles(
    root: str | Path,
    titles: dict[str, str],
    skip_existing: bool = False,
) -> ApplyResult:
    """只修改 Config 条目的 custom_title，并在首次修改前生成 .bak 备份。"""
    config_dir, _ = locate_dirs(root)
    wanted = {
        str(md5).strip().upper(): str(title).strip()
        for md5, title in titles.items()
        if str(title).strip()
    }
    result = ApplyResult()
    if not wanted:
        return result

    def ensure_backup_dir() -> Path:
        if result.backup_dir is not None:
            return result.backup_dir
        stamp = time.strftime("%Y%m%d-%H%M%S")
        directory = config_dir.parent / "ConfigBackup" / stamp
        directory.mkdir(parents=True, exist_ok=True)
        result.backup_dir = directory
        return directory

    for pack_file in _pack_config_files(config_dir):
        try:
            data, raw = _read_json(pack_file)
        except FunboxError as exc:
            result.errors.append(str(exc))
            continue
        entries = data.get("list")
        if not isinstance(entries, list):
            continue

        changed = 0
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            md5 = str(entry.get("md5") or "").strip().upper()
            if md5 not in wanted:
                continue
            new_title = wanted[md5]
            current = str(entry.get("custom_title") or "").strip()
            if current == new_title:
                continue
            if skip_existing and current:
                result.skipped_existing += 1
                continue
            entry["custom_title"] = new_title
            changed += 1

        if not changed:
            continue

        try:
            backup_dir = ensure_backup_dir()
            backup = backup_dir / pack_file.name
            if backup.exists():
                backup = backup_dir / f"{pack_file.name}.{int(time.time() * 1000) % 100000}"
            backup.write_bytes(raw)
            result.backups.append(backup)
        except OSError as exc:
            result.errors.append(f"无法备份 {pack_file.name}：{exc}")
            continue

        has_bom = raw.startswith(b"\xef\xbb\xbf")
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        payload = (b"\xef\xbb\xbf" if has_bom else b"") + text.encode("utf-8")
        tmp = pack_file.with_name(pack_file.name + ".tmp")
        try:
            tmp.write_bytes(payload)
            os.replace(tmp, pack_file)
        except OSError as exc:
            result.errors.append(f"写入 {pack_file.name} 失败：{exc}")
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            continue

        result.updated_entries += changed
        result.changed_files += 1

    return result
