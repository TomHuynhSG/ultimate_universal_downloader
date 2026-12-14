import json
import os
import threading
from pathlib import Path

from backend.core.paths import PROJECT_ROOT


SETTINGS_FILE = PROJECT_ROOT / "settings.json"


def _desktop_directory():
    """Return the signed-in user's redirected Desktop when Windows exposes it."""
    candidates = []
    if os.name == "nt":
        try:
            import winreg

            key_path = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                desktop, _value_type = winreg.QueryValueEx(key, "Desktop")
                if desktop:
                    candidates.append(Path(os.path.expandvars(desktop)).expanduser())
        except (OSError, ImportError, TypeError):
            pass

        if one_drive := os.environ.get("OneDrive"):
            candidates.append(Path(one_drive) / "Desktop")

    candidates.append(Path.home() / "Desktop")
    for candidate in candidates:
        try:
            if candidate.is_dir():
                return candidate.resolve(strict=False)
        except OSError:
            continue
    return candidates[0].resolve(strict=False)


_DESKTOP = _desktop_directory()
PERFORMANCE_PRESETS = {
    "images": {
        "Gentle": dict(max_concurrent_items=2, max_concurrent_per_host=1, max_extract_concurrency=1),
        "Balanced": dict(max_concurrent_items=6, max_concurrent_per_host=4, max_extract_concurrency=4),
        "Fast": dict(max_concurrent_items=10, max_concurrent_per_host=8, max_extract_concurrency=6),
    },
    "videos": {
        "Gentle": dict(
            video_max_concurrent_items=1, video_max_concurrent_per_host=1,
            video_range_connections=1, video_hls_fragments=1,
        ),
        "Balanced": dict(
            video_max_concurrent_items=6, video_max_concurrent_per_host=6,
            video_range_connections=5, video_hls_fragments=6,
        ),
        "Fast": dict(
            video_max_concurrent_items=10, video_max_concurrent_per_host=10,
            video_range_connections=8, video_hls_fragments=10,
        ),
    },
}
DEFAULT_SETTINGS = {
    "image_download_dir": str(_DESKTOP / "Images"),
    "video_download_dir": str(_DESKTOP / "Videos"),
    "dark_mode": True,
    "use_playwright": True,
    "max_concurrent_tasks": 3,
    "max_global_items": 15,
    **PERFORMANCE_PRESETS["images"]["Balanced"],
    **PERFORMANCE_PRESETS["videos"]["Balanced"],
    "request_timeout_seconds": 30,
    "ui_scale": 1.0,
}
_settings_lock = threading.RLock()


def upgrade_performance(settings):
    """Split a single legacy profile once. Keep queue and timeout choices intact."""
    settings = dict(settings or {})
    settings.pop("performance_presets", None)
    if any(key in settings for key in PERFORMANCE_PRESETS["videos"]["Balanced"]):
        return settings
    old_keys = (
        "max_concurrent_tasks", "max_concurrent_items", "max_global_items",
        "max_concurrent_per_host", "max_extract_concurrency", "request_timeout_seconds",
    )
    preset = {
        (1, 2, 2, 1, 1, 45): "Gentle",
        (2, 3, 6, 3, 4, 30): "Balanced",
        (4, 8, 24, 8, 12, 30): "Fast",
        (3, 5, 15, 6, 8, 30): "Balanced",
    }.get(tuple(settings.get(key) for key in old_keys))
    if preset:
        for profiles in PERFORMANCE_PRESETS.values():
            settings.update(profiles[preset])
    elif "max_concurrent_items" in settings or "max_concurrent_per_host" in settings:
        workers = int(settings.get("max_concurrent_items", 5))
        host = int(settings.get("max_concurrent_per_host", 6))
        settings.update(
            video_max_concurrent_items=max(workers, host),
            video_max_concurrent_per_host=host,
            video_range_connections=min(workers, 8),
            video_hls_fragments=min(host, 16),
        )
    return settings


def _validated(settings):
    settings = upgrade_performance(settings)
    result = DEFAULT_SETTINGS.copy()
    result.update(settings)
    result["max_concurrent_tasks"] = max(1, min(int(result["max_concurrent_tasks"] or 1), 20))
    result["max_concurrent_items"] = max(1, min(int(result["max_concurrent_items"] or 1), 50))
    result["max_global_items"] = max(1, min(int(result["max_global_items"] or 1), 200))
    result["max_concurrent_per_host"] = max(1, min(int(result["max_concurrent_per_host"] or 1), 50))
    result["max_extract_concurrency"] = max(1, min(int(result["max_extract_concurrency"] or 1), 50))
    for key, maximum in (
        ("video_max_concurrent_items", 50), ("video_max_concurrent_per_host", 50),
        ("video_range_connections", 8), ("video_hls_fragments", 16),
    ):
        result[key] = max(1, min(int(result[key] or 1), maximum))
    result["request_timeout_seconds"] = max(5, min(int(result["request_timeout_seconds"] or 30), 300))
    result["ui_scale"] = max(0.5, min(float(result["ui_scale"] or 1.0), 1.5))
    # Existing installations used one folder for both media types.
    legacy = result.pop("download_dir", None)
    for key in ("image_download_dir", "video_download_dir"):
        directory = settings.get(key) or legacy or DEFAULT_SETTINGS[key]
        result[key] = str(Path(os.path.expandvars(directory)).expanduser().resolve(strict=False))
    return result


def get_settings():
    with _settings_lock:
        if not SETTINGS_FILE.exists():
            return DEFAULT_SETTINGS.copy()
        try:
            with SETTINGS_FILE.open("r", encoding="utf-8") as f:
                return _validated(json.load(f))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return DEFAULT_SETTINGS.copy()


def save_settings(settings):
    validated = _validated(settings)
    temporary = SETTINGS_FILE.with_suffix(".json.tmp")
    with _settings_lock:
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        with temporary.open("w", encoding="utf-8") as f:
            json.dump(validated, f, indent=4)
        os.replace(temporary, SETTINGS_FILE)
    return validated
