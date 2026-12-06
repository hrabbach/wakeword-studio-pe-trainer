"""HTTP and WebSocket proxy server bridging Home Assistant and Voice Support."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse, urlunparse

import aiohttp
from aiohttp import WSMsgType, web

from .audio import AudioCaptureBuffer, bytes_to_ms, ms_to_bytes
from .config import CaptureConfig, ConfigStore, ProxyConfig
from .submitter import ClipPayload, WakeWordStudioSubmitter

_LOGGER = logging.getLogger(__name__)

SESSION: web.AppKey[aiohttp.ClientSession] = web.AppKey("session", aiohttp.ClientSession)
CONFIG_STORE: web.AppKey[ConfigStore] = web.AppKey("config_store", ConfigStore)
SUBMITTER: web.AppKey[WakeWordStudioSubmitter] = web.AppKey("submitter", WakeWordStudioSubmitter)
BACKGROUND_TASKS: web.AppKey[set[asyncio.Task[Any]]] = web.AppKey("background_tasks", set)


def _to_ws_url(http_url: str, path: str) -> str:
    parsed = urlparse(http_url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    base_path = parsed.path.rstrip("/")
    return urlunparse(parsed._replace(scheme=scheme, path=f"{base_path}{path}"))


def _decide_kind(event_type: str, reason: str | None, capture: CaptureConfig) -> str | None:
    """Map an upstream wake-word verdict to a WakeWordStudio clip kind, or None to skip."""
    if event_type == "wake-word-end":
        return "wake" if capture.accepted else None
    if event_type == "wake-word-rejected":
        if reason == "answered_elsewhere":
            return "wake" if capture.answered_elsewhere else None
        if reason == "refused_elsewhere":
            return "mistake" if capture.refused_elsewhere else None
        return "mistake" if capture.rejected else None
    return None


class _ProxyRunState:
    """Per-WebSocket-run state for capturing wake-word audio and verdict."""

    def __init__(self, config: ProxyConfig) -> None:
        self.config = config
        self.started_at = datetime.now(UTC).isoformat(timespec="seconds")
        self.satellite_id: str | None = None
        self.wake_word_phrase: str | None = None
        self.wake_word_audio_ms: int = 0
        self.audio_buffer = AudioCaptureBuffer(ms_to_bytes(config.capture.max_capture_ms))
        self.audio_ended = False
        self.verdict_kind: str | None = None
        self.verdict_reason: str | None = None
        self.target_end_ms: int | None = None
        self.dispatched = False

    def on_run_start(self, event: dict[str, Any]) -> None:
        sat_id = event.get("satellite_id")
        phrase = event.get("wake_word_phrase")
        self.satellite_id = None if sat_id is None else str(sat_id)
        self.wake_word_phrase = None if phrase is None else str(phrase)
        try:
            self.wake_word_audio_ms = int(event.get("wake_word_audio_ms") or 0)
        except (TypeError, ValueError):
            self.wake_word_audio_ms = 0

    def on_verdict(self, event: dict[str, Any]) -> None:
        if self.verdict_kind is not None or not self.config.capture.enabled:
            return
        if not self.wake_word_phrase or self.wake_word_audio_ms <= 0:
            return

        event_type = str(event.get("type") or "")
        output = event.get("wake_word_output")
        output_dict = output if isinstance(output, dict) else {}
        raw_reason = output_dict.get("reason")
        reason = None if raw_reason is None else str(raw_reason)

        kind = _decide_kind(event_type, reason, self.config.capture)
        if kind is None:
            return

        end_ms = self.wake_word_audio_ms
        if event_type == "wake-word-end":
            refined = output_dict.get("wake_word_audio_ms")
            if isinstance(refined, (int, float)) and refined > 0:
                end_ms = int(refined)

        self.verdict_kind = kind
        self.verdict_reason = reason
        self.target_end_ms = end_ms + self.config.capture.post_roll_ms

    def ready_to_dispatch(self, *, force: bool = False) -> bool:
        if self.dispatched or self.verdict_kind is None or self.target_end_ms is None:
            return False
        if force or self.audio_ended:
            return True
        return len(self.audio_buffer) >= ms_to_bytes(self.target_end_ms)

    def build_payload(self) -> ClipPayload | None:
        if self.dispatched or self.verdict_kind is None or self.target_end_ms is None:
            return None
        if not self.wake_word_phrase:
            return None

        self.dispatched = True
        pcm = self.audio_buffer.slice_ms(self.target_end_ms)
        if bytes_to_ms(len(pcm)) < self.config.capture.min_clip_ms:
            _LOGGER.debug(
                "%s: skipping short clip (%d ms < %d ms)",
                self.satellite_id or "unknown",
                bytes_to_ms(len(pcm)),
                self.config.capture.min_clip_ms,
            )
            return None

        device_mapping = self.config.resolve_device(self.satellite_id)
        model = self.config.resolve_model(self.wake_word_phrase)
        return ClipPayload(
            device=device_mapping.device,
            slot=device_mapping.slot,
            kind=self.verdict_kind,
            model=model,
            at=self.started_at,
            pcm=pcm,
            satellite_id=self.satellite_id,
            reason=self.verdict_reason,
        )


def _schedule_upload(
    app: web.Application,
    submitter: WakeWordStudioSubmitter,
    payload: ClipPayload,
) -> None:
    tasks = app[BACKGROUND_TASKS]
    task = asyncio.create_task(submitter.submit(payload), name="wakeword-studio-upload")
    tasks.add(task)
    task.add_done_callback(tasks.discard)


async def _health(request: web.Request) -> web.Response:
    cfg = request.app[CONFIG_STORE].current
    session = request.app[SESSION]
    url = f"{cfg.upstream_url}/health"
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=5.0)) as resp:
            body = await resp.text()
            if resp.status == 200:
                return web.Response(text=body or "ok", status=200)
            return web.Response(text=body or "upstream unhealthy", status=503)
    except (aiohttp.ClientError, TimeoutError) as err:
        _LOGGER.debug("Upstream health check failed (%s): %s", url, err)
        return web.Response(text="upstream unavailable", status=503)


async def _info(request: web.Request) -> web.Response:
    cfg = request.app[CONFIG_STORE].reload_if_changed()
    session = request.app[SESSION]
    url = f"{cfg.upstream_url}/info"
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=5.0)) as resp:
            if resp.status != 200:
                text = await resp.text()
                return web.Response(text=text, status=resp.status)
            info_data: dict[str, Any] = await resp.json()
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        _LOGGER.warning("Failed to fetch upstream /info from %s: %s", url, err)
        return web.json_response(
            {"error": "upstream_unavailable", "message": str(err)}, status=502
        )

    upstream_words = info_data.get("wake_words")
    if isinstance(upstream_words, list):
        info_data["wake_words"] = cfg.merge_info_wake_words(upstream_words)
    if cfg.proxy_name:
        info_data["name"] = cfg.proxy_name
    return web.json_response(info_data)


async def _run(request: web.Request) -> web.WebSocketResponse:
    cfg = request.app[CONFIG_STORE].reload_if_changed()
    session = request.app[SESSION]
    submitter = request.app[SUBMITTER]

    client_ws = web.WebSocketResponse()
    await client_ws.prepare(request)

    ws_url = _to_ws_url(cfg.upstream_url, "/run")
    try:
        upstream_cm = session.ws_connect(ws_url, heartbeat=None)
        upstream_ws = await upstream_cm.__aenter__()
    except (aiohttp.ClientError, TimeoutError) as err:
        _LOGGER.warning("Cannot connect to upstream Voice Support at %s: %s", ws_url, err)
        await client_ws.send_json(
            {
                "type": "error",
                "code": "upstream_unavailable",
                "message": "Voice Support upstream is unavailable",
            }
        )
        await client_ws.close()
        return client_ws

    state = _ProxyRunState(cfg)

    def maybe_dispatch(*, force: bool = False) -> None:
        if state.ready_to_dispatch(force=force):
            payload = state.build_payload()
            if payload is not None:
                _schedule_upload(request.app, submitter, payload)

    async def ha_to_upstream() -> None:
        async for msg in client_ws:
            if msg.type == WSMsgType.BINARY:
                state.audio_buffer.append(msg.data)
                await upstream_ws.send_bytes(msg.data)
                maybe_dispatch()
            elif msg.type == WSMsgType.TEXT:
                try:
                    event = json.loads(msg.data)
                except ValueError:
                    event = None
                if isinstance(event, dict):
                    event_type = event.get("type")
                    if event_type == "run-start":
                        state.on_run_start(event)
                    elif event_type == "audio-end":
                        state.audio_ended = True
                await upstream_ws.send_str(msg.data)
                if state.audio_ended:
                    maybe_dispatch()

    async def upstream_to_ha() -> None:
        async for msg in upstream_ws:
            if msg.type == WSMsgType.TEXT:
                if not client_ws.closed:
                    await client_ws.send_str(msg.data)
                try:
                    event = json.loads(msg.data)
                except ValueError:
                    event = None
                if isinstance(event, dict) and event.get("type") in {
                    "wake-word-end",
                    "wake-word-rejected",
                }:
                    state.on_verdict(event)
                    maybe_dispatch()
            elif msg.type == WSMsgType.BINARY and not client_ws.closed:
                await client_ws.send_bytes(msg.data)

    t_in = asyncio.create_task(ha_to_upstream(), name="proxy-ha-to-upstream")
    t_out = asyncio.create_task(upstream_to_ha(), name="proxy-upstream-to-ha")

    try:
        _, pending = await asyncio.wait({t_in, t_out}, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        await asyncio.gather(t_in, t_out, return_exceptions=True)
    finally:
        maybe_dispatch(force=True)
        try:
            await upstream_cm.__aexit__(None, None, None)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Ignoring error while closing upstream websocket: %s", err)
        if not client_ws.closed:
            await client_ws.close()

    return client_ws


def build_app(
    config_store: ConfigStore,
    *,
    enable_startup_ping: bool = True,
) -> web.Application:
    """Create the aiohttp proxy application."""
    app = web.Application()
    app[CONFIG_STORE] = config_store
    app[BACKGROUND_TASKS] = set()

    async def on_startup(application: web.Application) -> None:
        session = aiohttp.ClientSession()
        submitter = WakeWordStudioSubmitter(session, config_store)
        application[SESSION] = session
        application[SUBMITTER] = submitter
        if enable_startup_ping and config_store.current.wakeword_studio.ping_on_startup:
            task = asyncio.create_task(submitter.ping(), name="wakeword-studio-startup-ping")
            application[BACKGROUND_TASKS].add(task)
            task.add_done_callback(application[BACKGROUND_TASKS].discard)

    async def on_cleanup(application: web.Application) -> None:
        pending = list(application[BACKGROUND_TASKS])
        if pending:
            _, still_pending = await asyncio.wait(pending, timeout=5.0)
            for task in still_pending:
                task.cancel()
            if still_pending:
                await asyncio.gather(*still_pending, return_exceptions=True)
        await application[SESSION].close()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    app.add_routes(
        [
            web.get("/health", _health),
            web.get("/info", _info),
            web.get("/run", _run),
        ]
    )
    return app
