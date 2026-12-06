"""Asynchronous WakeWordStudio clip uploader."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import aiohttp

from .audio import MAX_WAV_BYTES, MIN_WAV_BYTES, pcm_to_wav
from .config import ConfigStore

_LOGGER = logging.getLogger(__name__)


def resolve_clip_urls(base_url: str) -> tuple[str, str]:
    """Derive the WakeWordStudio clips POST URL and ping GET URL from a base URL."""
    base = base_url.strip().rstrip("/")
    if not base:
        return "", ""
    if base.endswith(("/api/clips", "/clips")):
        return base, f"{base}/ping"
    if base.endswith(("/api/wake_word_studio", "/api/sprachmodell")):
        return f"{base}/api/clips", f"{base}/api/clips/ping"
    return f"{base}/api/wake_word_studio/api/clips", f"{base}/api/wake_word_studio/api/clips/ping"


@dataclass(frozen=True)
class ClipPayload:
    """Captured wake-word audio clip and associated metadata."""

    device: str
    slot: str
    kind: str
    model: str
    at: str
    pcm: bytes
    satellite_id: str | None = None
    reason: str | None = None


def _compact_utc_timestamp(iso_ts: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_ts).astimezone(UTC)
    except ValueError:
        dt = datetime.now(UTC)
    return dt.strftime("%Y%m%d-%H%M%S")


class WakeWordStudioSubmitter:
    """Submits captured wake-word WAV clips to WakeWordStudio's TECHO-compatible API."""

    def __init__(self, session: aiohttp.ClientSession, config_store: ConfigStore) -> None:
        self._session = session
        self._config_store = config_store

    async def ping(self) -> bool:
        """Check connectivity and trainer key against WakeWordStudio's ping endpoint."""
        cfg = self._config_store.current.wakeword_studio
        if not cfg.url or not cfg.key:
            _LOGGER.warning(
                "WakeWordStudio URL or key is not configured; clip uploads will be skipped"
            )
            return False

        _, ping_url = resolve_clip_urls(cfg.url)
        timeout = aiohttp.ClientTimeout(total=cfg.timeout_seconds)
        headers = {"Authorization": f"Bearer {cfg.key}"}
        try:
            async with self._session.get(ping_url, headers=headers, timeout=timeout) as resp:
                if resp.status == 200:
                    _LOGGER.info("Connected to WakeWordStudio clip endpoint (%s)", ping_url)
                    return True
                if resp.status == 403:
                    _LOGGER.error(
                        "WakeWordStudio rejected the trainer key (HTTP 403) at %s", ping_url
                    )
                    return False
                body = await resp.text()
                _LOGGER.warning(
                    "WakeWordStudio ping returned HTTP %d from %s: %s",
                    resp.status,
                    ping_url,
                    body[:200],
                )
                return False
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.warning("Unable to reach WakeWordStudio at %s: %s", ping_url, err)
            return False

    async def submit(self, payload: ClipPayload) -> str | None:
        """Convert PCM to WAV, optionally save locally, and upload to WakeWordStudio."""
        cfg = self._config_store.current.wakeword_studio
        wav_bytes = pcm_to_wav(payload.pcm)

        if len(wav_bytes) < MIN_WAV_BYTES or len(wav_bytes) > MAX_WAV_BYTES:
            _LOGGER.warning(
                "Skipping clip for %s (%s): WAV size %d bytes outside [%d, %d]",
                payload.device,
                payload.kind,
                len(wav_bytes),
                MIN_WAV_BYTES,
                MAX_WAV_BYTES,
            )
            return "invalid_size"

        clip_name = f"{payload.kind}_{_compact_utc_timestamp(payload.at)}_{uuid4().hex[:8]}"
        meta: dict[str, Any] = {
            "name": clip_name,
            "device": payload.device,
            "kind": payload.kind,
            "at": payload.at,
            "model": payload.model,
            "slot": payload.slot,
        }

        if cfg.save_local_dir:
            self._save_local(Path(cfg.save_local_dir), payload, clip_name, wav_bytes, meta)

        if cfg.dry_run:
            _LOGGER.info(
                "[dry-run] Would submit clip %s (device=%s, slot=%s, kind=%s, model=%s, bytes=%d)",
                clip_name,
                payload.device,
                payload.slot,
                payload.kind,
                payload.model,
                len(wav_bytes),
            )
            return "dry_run"

        if not cfg.url or not cfg.key:
            _LOGGER.debug("Skipping upload for %s: WakeWordStudio URL/key not configured", clip_name)
            return "unconfigured"

        clips_url, _ = resolve_clip_urls(cfg.url)
        form = aiohttp.FormData()
        form.add_field(
            "audio",
            wav_bytes,
            filename=f"{clip_name}.wav",
            content_type="audio/wav",
        )
        form.add_field("meta", json.dumps(meta))

        timeout = aiohttp.ClientTimeout(total=cfg.timeout_seconds)
        headers = {"Authorization": f"Bearer {cfg.key}"}

        try:
            async with self._session.post(
                clips_url, headers=headers, data=form, timeout=timeout
            ) as resp:
                text = await resp.text()
                if resp.status == 200:
                    try:
                        data = json.loads(text)
                    except ValueError:
                        data = {}
                    stored = str(data.get("stored") or "ok")
                    if stored == "kein_wort":
                        _LOGGER.warning(
                            "WakeWordStudio returned 'kein_wort' for clip %s "
                            "(device=%s, slot=%s, model=%s). Assign this device+slot or "
                            "matching model name to a word in WakeWordStudio.",
                            clip_name,
                            payload.device,
                            payload.slot,
                            payload.model,
                        )
                    else:
                        _LOGGER.info(
                            "Submitted clip %s -> WakeWordStudio (%s) "
                            "[device=%s, slot=%s, kind=%s, model=%s, reason=%s]",
                            clip_name,
                            stored,
                            payload.device,
                            payload.slot,
                            payload.kind,
                            payload.model,
                            payload.reason,
                        )
                    return stored

                if resp.status == 403:
                    _LOGGER.error(
                        "WakeWordStudio rejected clip %s (HTTP 403): invalid trainer key",
                        clip_name,
                    )
                    return None

                _LOGGER.warning(
                    "WakeWordStudio rejected clip %s with HTTP %d: %s",
                    clip_name,
                    resp.status,
                    text[:300],
                )
                return None
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.warning("Failed to upload clip %s to %s: %s", clip_name, clips_url, err)
            return None

    def _save_local(
        self,
        base_dir: Path,
        payload: ClipPayload,
        clip_name: str,
        wav_bytes: bytes,
        meta: dict[str, Any],
    ) -> None:
        try:
            device_dir = base_dir / payload.device
            device_dir.mkdir(parents=True, exist_ok=True)
            (device_dir / f"{clip_name}.wav").write_bytes(wav_bytes)
            sidecar = {
                **meta,
                "satellite_id": payload.satellite_id,
                "reason": payload.reason,
            }
            (device_dir / f"{clip_name}.json").write_text(
                json.dumps(sidecar, indent=2), encoding="utf-8"
            )
        except OSError as err:
            _LOGGER.warning("Failed to write local debug clip %s: %s", clip_name, err)
