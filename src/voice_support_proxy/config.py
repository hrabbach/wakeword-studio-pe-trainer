"""Configuration loading, device/model resolution, and hot-reload support."""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

_LOGGER = logging.getLogger(__name__)


def normalize_wake_word(wake_word: str) -> str:
    """Normalize wake word IDs and phrases identically to OHF Voice Support."""
    return "".join(
        c
        for c in wake_word.lower().replace("-", "_").replace(" ", "_")
        if c.isalnum() or c == "_"
    )


def _normalize_device_name(name: str) -> str:
    """Normalize a device identifier to match WakeWordStudio ESPHome node naming."""
    return name.strip().replace("-", "_").replace(" ", "_").replace(".", "_")


def _parse_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off", ""}:
        return False
    return default


def _parse_csv(value: str | None) -> list[str]:
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


@dataclass(frozen=True)
class ExtraWakeWord:
    """An additional wake word advertised in GET /info."""

    id: str
    phrase: str
    model: str | None = None


@dataclass(frozen=True)
class WakeWordStudioConfig:
    """Target WakeWordStudio connection and upload settings."""

    url: str = ""
    key: str = ""
    timeout_seconds: float = 10.0
    ping_on_startup: bool = True
    dry_run: bool = False
    save_local_dir: str = ""


@dataclass(frozen=True)
class CaptureConfig:
    """Controls which Voice Support verdicts trigger clip capture and slicing."""

    enabled: bool = True
    accepted: bool = True
    rejected: bool = True
    answered_elsewhere: bool = False
    refused_elsewhere: bool = False
    post_roll_ms: int = 0
    min_clip_ms: int = 200
    max_capture_ms: int = 5000


@dataclass(frozen=True)
class DeviceMapping:
    """Target WakeWordStudio device node name and slot."""

    device: str
    slot: str = "1"


@dataclass(frozen=True)
class DeviceResolutionConfig:
    """Automatic conversion rules from HA satellite_id to ESPHome node name."""

    strip_prefix: str = "assist_satellite."
    strip_suffix: str = "_assist_satellite"
    default_slot: str = "1"
    fallback_device: str = "unknown_satellite"


@dataclass(frozen=True)
class ProxyConfig:
    """Complete proxy runtime configuration."""

    upstream_url: str = "http://voice-support:10900"
    listen_host: str = "0.0.0.0"
    listen_port: int = 10900
    proxy_name: str | None = None
    enable_mdns: bool = False
    mdns_name: str | None = None
    log_level: str = "INFO"
    wakeword_studio: WakeWordStudioConfig = field(default_factory=WakeWordStudioConfig)
    extra_wake_words: list[ExtraWakeWord] = field(default_factory=list)
    exclude_wake_words: set[str] = field(default_factory=set)
    wake_word_models: dict[str, str] = field(default_factory=dict)
    capture: CaptureConfig = field(default_factory=CaptureConfig)
    device_resolution: DeviceResolutionConfig = field(default_factory=DeviceResolutionConfig)
    devices: dict[str, DeviceMapping] = field(default_factory=dict)

    def resolve_device(self, satellite_id: str | None) -> DeviceMapping:
        """Resolve an HA satellite_id into a WakeWordStudio device node name and slot."""
        if satellite_id and satellite_id in self.devices:
            mapped = self.devices[satellite_id]
            return DeviceMapping(
                device=_normalize_device_name(mapped.device) or self.device_resolution.fallback_device,
                slot=str(mapped.slot or self.device_resolution.default_slot),
            )

        if satellite_id:
            cleaned = satellite_id.strip()
            prefix = self.device_resolution.strip_prefix
            suffix = self.device_resolution.strip_suffix
            if prefix and cleaned.startswith(prefix):
                cleaned = cleaned[len(prefix) :]
            if suffix and cleaned.endswith(suffix):
                cleaned = cleaned[: -len(suffix)]
            cleaned = _normalize_device_name(cleaned).strip("_")
            return DeviceMapping(
                device=cleaned or self.device_resolution.fallback_device,
                slot=self.device_resolution.default_slot,
            )

        return DeviceMapping(
            device=self.device_resolution.fallback_device,
            slot=self.device_resolution.default_slot,
        )

    def resolve_model(self, wake_word_phrase: str) -> str:
        """Map a wake word phrase to the WakeWordStudio model/word identifier."""
        norm = normalize_wake_word(wake_word_phrase)
        if norm in self.wake_word_models:
            return self.wake_word_models[norm]
        for extra in self.extra_wake_words:
            if extra.model and (
                normalize_wake_word(extra.id) == norm
                or normalize_wake_word(extra.phrase) == norm
            ):
                return extra.model
        return wake_word_phrase

    def merge_info_wake_words(
        self, upstream_wake_words: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Filter excluded wake words and append non-duplicate extra wake words."""
        merged: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        for entry in upstream_wake_words:
            if not isinstance(entry, dict):
                continue
            entry_id = str(entry.get("id") or "")
            entry_phrase = entry.get("phrase")
            norm_id = normalize_wake_word(entry_id) if entry_id else ""
            norm_phrase = normalize_wake_word(str(entry_phrase)) if entry_phrase else ""
            if norm_id in self.exclude_wake_words or (
                norm_phrase and norm_phrase in self.exclude_wake_words
            ):
                continue
            if norm_id:
                seen_ids.add(norm_id)
            merged.append(dict(entry))

        for extra in self.extra_wake_words:
            norm_id = normalize_wake_word(extra.id)
            norm_phrase = normalize_wake_word(extra.phrase)
            if norm_id in self.exclude_wake_words or norm_phrase in self.exclude_wake_words:
                continue
            if norm_id in seen_ids:
                continue
            seen_ids.add(norm_id)
            merged.append({"id": extra.id, "phrase": extra.phrase})

        return merged


def _parse_extra_wake_word(raw: Any) -> ExtraWakeWord | None:
    if isinstance(raw, str):
        phrase = raw.strip()
        if not phrase:
            return None
        return ExtraWakeWord(id=normalize_wake_word(phrase), phrase=phrase)
    if isinstance(raw, Mapping):
        raw_phrase = str(raw.get("phrase") or raw.get("id") or "").strip()
        raw_id = str(raw.get("id") or "").strip()
        if not raw_phrase and not raw_id:
            return None
        phrase = raw_phrase or raw_id.replace("_", " ")
        wid = raw_id or normalize_wake_word(phrase)
        model = str(raw["model"]).strip() if raw.get("model") else None
        return ExtraWakeWord(id=wid, phrase=phrase, model=model)
    return None


def _parse_devices(raw_devices: Any, default_slot: str) -> dict[str, DeviceMapping]:
    parsed: dict[str, DeviceMapping] = {}
    if not isinstance(raw_devices, Mapping):
        return parsed
    for sat_id, val in raw_devices.items():
        key = str(sat_id).strip()
        if not key:
            continue
        if isinstance(val, str):
            parsed[key] = DeviceMapping(device=val.strip(), slot=default_slot)
        elif isinstance(val, Mapping):
            device_name = str(val.get("device") or val.get("node") or "").strip()
            if not device_name:
                continue
            slot = str(val.get("slot") or default_slot).strip() or default_slot
            parsed[key] = DeviceMapping(device=device_name, slot=slot)
    return parsed


def load_config(
    config_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> ProxyConfig:
    """Load configuration from an optional YAML file and apply environment overrides."""
    environ = os.environ if env is None else env
    raw: dict[str, Any] = {}

    if config_path is not None:
        path = Path(config_path)
        if path.is_file():
            content = path.read_text(encoding="utf-8")
            loaded = yaml.safe_load(content)
            if isinstance(loaded, dict):
                raw = loaded
            elif loaded is not None:
                raise ValueError(f"Expected mapping at root of {path}, got {type(loaded).__name__}")

    proxy_raw = raw.get("proxy") if isinstance(raw.get("proxy"), Mapping) else {}
    wws_raw = raw.get("wakeword_studio") if isinstance(raw.get("wakeword_studio"), Mapping) else {}
    cap_raw = raw.get("capture") if isinstance(raw.get("capture"), Mapping) else {}
    res_raw = (
        raw.get("device_resolution") if isinstance(raw.get("device_resolution"), Mapping) else {}
    )

    upstream_url = str(
        environ.get("UPSTREAM_URL")
        or proxy_raw.get("upstream_url")
        or raw.get("upstream_url")
        or "http://voice-support:10900"
    ).rstrip("/")
    listen_host = str(
        environ.get("LISTEN_HOST") or proxy_raw.get("listen_host") or "0.0.0.0"
    ).strip()
    listen_port = int(environ.get("LISTEN_PORT") or proxy_raw.get("listen_port") or 10900)
    proxy_name_val = environ.get("PROXY_NAME", proxy_raw.get("name"))
    proxy_name = str(proxy_name_val).strip() if proxy_name_val else None

    enable_mdns = _parse_bool(
        environ.get("ENABLE_MDNS", proxy_raw.get("enable_mdns", False)), default=False
    )
    mdns_name_val = environ.get("MDNS_NAME", proxy_raw.get("mdns_name"))
    mdns_name = str(mdns_name_val).strip() if mdns_name_val else None
    log_level = str(
        environ.get("LOG_LEVEL") or proxy_raw.get("log_level") or "INFO"
    ).strip().upper()

    wws = WakeWordStudioConfig(
        url=str(environ.get("WAKEWORD_STUDIO_URL") or wws_raw.get("url") or "").strip(),
        key=str(environ.get("WAKEWORD_STUDIO_KEY") or wws_raw.get("key") or "").strip(),
        timeout_seconds=float(
            environ.get("WAKEWORD_STUDIO_TIMEOUT") or wws_raw.get("timeout_seconds") or 10.0
        ),
        ping_on_startup=_parse_bool(
            environ.get("WAKEWORD_STUDIO_PING_ON_STARTUP", wws_raw.get("ping_on_startup", True)),
            default=True,
        ),
        dry_run=_parse_bool(
            environ.get("WAKEWORD_STUDIO_DRY_RUN", wws_raw.get("dry_run", False)),
            default=False,
        ),
        save_local_dir=str(
            environ.get("WAKEWORD_STUDIO_SAVE_LOCAL_DIR") or wws_raw.get("save_local_dir") or ""
        ).strip(),
    )

    capture = CaptureConfig(
        enabled=_parse_bool(cap_raw.get("enabled", True), default=True),
        accepted=_parse_bool(cap_raw.get("accepted", True), default=True),
        rejected=_parse_bool(cap_raw.get("rejected", True), default=True),
        answered_elsewhere=_parse_bool(cap_raw.get("answered_elsewhere", False), default=False),
        refused_elsewhere=_parse_bool(cap_raw.get("refused_elsewhere", False), default=False),
        post_roll_ms=max(0, int(cap_raw.get("post_roll_ms", 0))),
        min_clip_ms=max(0, int(cap_raw.get("min_clip_ms", 200))),
        max_capture_ms=max(500, int(cap_raw.get("max_capture_ms", 5000))),
    )

    default_slot = str(res_raw.get("default_slot", "1")).strip() or "1"
    device_resolution = DeviceResolutionConfig(
        strip_prefix=str(res_raw.get("strip_prefix", "assist_satellite.")),
        strip_suffix=str(res_raw.get("strip_suffix", "_assist_satellite")),
        default_slot=default_slot,
        fallback_device=str(res_raw.get("fallback_device", "unknown_satellite")).strip()
        or "unknown_satellite",
    )

    devices = _parse_devices(raw.get("devices"), default_slot=default_slot)

    extra_wake_words: list[ExtraWakeWord] = []
    seen_extra: set[str] = set()
    raw_extras = raw.get("extra_wake_words")
    if isinstance(raw_extras, list):
        for item in raw_extras:
            parsed = _parse_extra_wake_word(item)
            if parsed is not None:
                norm = normalize_wake_word(parsed.id)
                if norm not in seen_extra:
                    seen_extra.add(norm)
                    extra_wake_words.append(parsed)
    for phrase in _parse_csv(environ.get("EXTRA_WAKE_WORDS")):
        parsed = _parse_extra_wake_word(phrase)
        if parsed is not None:
            norm = normalize_wake_word(parsed.id)
            if norm not in seen_extra:
                seen_extra.add(norm)
                extra_wake_words.append(parsed)

    exclude_wake_words: set[str] = set()
    raw_excludes = raw.get("exclude_wake_words")
    if isinstance(raw_excludes, list):
        for item in raw_excludes:
            norm = normalize_wake_word(str(item))
            if norm:
                exclude_wake_words.add(norm)
    for item in _parse_csv(environ.get("EXCLUDE_WAKE_WORDS")):
        norm = normalize_wake_word(item)
        if norm:
            exclude_wake_words.add(norm)

    wake_word_models: dict[str, str] = {}
    raw_models = raw.get("wake_word_models")
    if isinstance(raw_models, Mapping):
        for k, v in raw_models.items():
            norm = normalize_wake_word(str(k))
            if norm and v is not None:
                wake_word_models[norm] = str(v).strip()

    return ProxyConfig(
        upstream_url=upstream_url,
        listen_host=listen_host,
        listen_port=listen_port,
        proxy_name=proxy_name,
        enable_mdns=enable_mdns,
        mdns_name=mdns_name,
        log_level=log_level,
        wakeword_studio=wws,
        extra_wake_words=extra_wake_words,
        exclude_wake_words=exclude_wake_words,
        wake_word_models=wake_word_models,
        capture=capture,
        device_resolution=device_resolution,
        devices=devices,
    )


class ConfigStore:
    """Holds the active ProxyConfig and hot-reloads when the YAML file changes."""

    def __init__(
        self,
        config_path: str | Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.config_path = Path(config_path) if config_path is not None else None
        self._env = env
        self._config = load_config(self.config_path, env=self._env)
        self._mtime_ns = self._current_mtime_ns()

    @property
    def current(self) -> ProxyConfig:
        """Return the active configuration without checking disk."""
        return self._config

    def _current_mtime_ns(self) -> int | None:
        if self.config_path is None:
            return None
        try:
            return self.config_path.stat().st_mtime_ns
        except OSError:
            return None

    def reload_if_changed(self) -> ProxyConfig:
        """Reload configuration from disk if the config file's mtime changed."""
        new_mtime = self._current_mtime_ns()
        if new_mtime == self._mtime_ns:
            return self._config
        try:
            updated = load_config(self.config_path, env=self._env)
        except Exception as err:  # noqa: BLE001
            _LOGGER.error(
                "Failed to reload config from %s; keeping previous configuration: %s",
                self.config_path,
                err,
            )
            self._mtime_ns = new_mtime
            return self._config
        self._config = updated
        self._mtime_ns = new_mtime
        _LOGGER.info("Reloaded configuration from %s", self.config_path)
        return self._config
