"""Unit tests for configuration loading, device/model resolution, and hot-reload."""

from __future__ import annotations

import os
from pathlib import Path

from voice_support_proxy.config import ConfigStore, load_config, normalize_wake_word


def test_normalize_wake_word() -> None:
    assert normalize_wake_word("Okay Nabu!") == "okay_nabu"
    assert normalize_wake_word("hey-jarvis") == "hey_jarvis"
    assert normalize_wake_word("hey_mycroft") == "hey_mycroft"


def test_defaults_without_yaml_file(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "missing.yaml", env={})
    assert cfg.upstream_url == "http://voice-support:10900"
    assert cfg.listen_host == "0.0.0.0"
    assert cfg.listen_port == 10900
    assert cfg.capture.enabled is True
    assert cfg.capture.answered_elsewhere is False


def test_yaml_and_env_override_precedence(tmp_path: Path) -> None:
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        """
proxy:
  upstream_url: http://from-yaml:10900
  listen_port: 10901
  name: YAML Name
wakeword_studio:
  url: http://ha-yaml:8123
  key: yaml-key
  dry_run: false
extra_wake_words:
  - id: hey_lumi
    phrase: hey lumi
    model: lumi_model
exclude_wake_words:
  - hey mycroft
devices:
  assist_satellite.kitchen_pe: kitchen_node
  assist_satellite.office_pe:
    device: office-node
    slot: "2"
wake_word_models:
  okay_nabu: okay_nabu_custom
""",
        encoding="utf-8",
    )

    env = {
        "UPSTREAM_URL": "http://from-env:10902",
        "WAKEWORD_STUDIO_KEY": "env-key",
        "WAKEWORD_STUDIO_DRY_RUN": "true",
        "EXTRA_WAKE_WORDS": "hey computer, hey lumi",
        "EXCLUDE_WAKE_WORDS": "hey_jarvis",
    }
    cfg = load_config(config_file, env=env)

    assert cfg.upstream_url == "http://from-env:10902"
    assert cfg.listen_port == 10901
    assert cfg.proxy_name == "YAML Name"
    assert cfg.wakeword_studio.url == "http://ha-yaml:8123"
    assert cfg.wakeword_studio.key == "env-key"
    assert cfg.wakeword_studio.dry_run is True

    # Device resolution
    kitchen = cfg.resolve_device("assist_satellite.kitchen_pe")
    assert kitchen.device == "kitchen_node" and kitchen.slot == "1"

    office = cfg.resolve_device("assist_satellite.office_pe")
    assert office.device == "office_node" and office.slot == "2"

    auto = cfg.resolve_device("assist_satellite.hall-voice_assist_satellite")
    assert auto.device == "hall_voice" and auto.slot == "1"

    fallback = cfg.resolve_device(None)
    assert fallback.device == "unknown_satellite" and fallback.slot == "1"

    # Model resolution
    assert cfg.resolve_model("Okay Nabu") == "okay_nabu_custom"
    assert cfg.resolve_model("hey lumi") == "lumi_model"
    assert cfg.resolve_model("hey computer") == "hey computer"

    # Merging /info wake words
    merged = cfg.merge_info_wake_words(
        [
            {"id": "okay_nabu", "phrase": "okay nabu"},
            {"id": "hey_jarvis", "phrase": "hey jarvis"},
            {"id": "hey_mycroft", "phrase": "hey mycroft"},
        ]
    )
    assert merged == [
        {"id": "okay_nabu", "phrase": "okay nabu"},
        {"id": "hey_lumi", "phrase": "hey lumi"},
        {"id": "hey_computer", "phrase": "hey computer"},
    ]


def test_hot_reload_and_invalid_yaml_fallback(tmp_path: Path) -> None:
    config_file = tmp_path / "config.yaml"
    config_file.write_text("extra_wake_words:\n  - hey lumi\n", encoding="utf-8")

    store = ConfigStore(config_file, env={})
    assert [w.id for w in store.current.extra_wake_words] == ["hey_lumi"]

    # Update mtime explicitly so fast filesystem timestamps still trigger reload
    config_file.write_text("extra_wake_words:\n  - hey nova\n", encoding="utf-8")
    stat = config_file.stat()
    os.utime(config_file, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))

    reloaded = store.reload_if_changed()
    assert [w.id for w in reloaded.extra_wake_words] == ["hey_nova"]

    # Write invalid YAML; store must keep previous valid config
    config_file.write_text("extra_wake_words: [unclosed", encoding="utf-8")
    stat = config_file.stat()
    os.utime(config_file, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000))

    after_error = store.reload_if_changed()
    assert [w.id for w in after_error.extra_wake_words] == ["hey_nova"]
