"""End-to-end integration tests with fake upstream Voice Support and WakeWordStudio."""

from __future__ import annotations

import asyncio
import io
import json
import os
import wave
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

from voice_support_proxy.audio import SAMPLE_RATE, bytes_to_ms, ms_to_bytes
from voice_support_proxy.config import ConfigStore
from voice_support_proxy.server import BACKGROUND_TASKS, build_app


def _make_pcm(ms: int, fill: bytes = b"\x10\x00") -> bytes:
    return fill * (ms_to_bytes(ms) // 2)


async def _wait_for_uploads(app: web.Application) -> None:
    pending = list(app[BACKGROUND_TASKS])
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


class FakeUpstream:
    """In-memory fake Voice Support server."""

    def __init__(self) -> None:
        self.healthy = True
        self.wake_words = [
            {"id": "okay_nabu", "phrase": "okay nabu"},
            {"id": "hey_jarvis", "phrase": "hey jarvis"},
            {"id": "hey_mycroft", "phrase": "hey mycroft"},
        ]
        self.mode = "accept"
        self.received_runs: list[dict[str, Any]] = []

    def create_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/health", self._health)
        app.router.add_get("/info", self._info)
        app.router.add_get("/run", self._run)
        return app

    async def _health(self, _request: web.Request) -> web.Response:
        if self.healthy:
            return web.Response(text="ok")
        return web.Response(text="down", status=503)

    async def _info(self, _request: web.Request) -> web.Response:
        return web.json_response(
            {
                "api_version": 1,
                "name": "Voice Support",
                "version": "1.0",
                "max_run_ms": 30000,
                "wake_words": self.wake_words,
            }
        )

    async def _run(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)

        run_start: dict[str, Any] | None = None
        pcm_total = 0

        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                pcm_total += len(msg.data)
                continue
            if msg.type != WSMsgType.TEXT:
                continue
            event = json.loads(msg.data)
            etype = event.get("type")
            if etype == "run-start":
                run_start = event
                phrase = event.get("wake_word_phrase")
                ww_ms = int(event.get("wake_word_audio_ms") or 0)
                if phrase and ww_ms > 0:
                    if self.mode == "accept":
                        await ws.send_json(
                            {
                                "type": "wake-word-end",
                                "wake_word_output": {
                                    "wake_word_phrase": phrase,
                                    "wake_word_audio_ms": max(200, ww_ms - 100),
                                },
                            }
                        )
                        await ws.send_json({"type": "stt-vad-start", "timestamp": ww_ms + 200})
                    elif self.mode == "reject_confusable":
                        await ws.send_json(
                            {
                                "type": "wake-word-rejected",
                                "wake_word_output": {
                                    "wake_word_phrase": phrase,
                                    "reason": "confusable",
                                },
                            }
                        )
                        break
                    elif self.mode == "answered_elsewhere":
                        await ws.send_json(
                            {
                                "type": "wake-word-rejected",
                                "wake_word_output": {
                                    "wake_word_phrase": phrase,
                                    "reason": "answered_elsewhere",
                                },
                            }
                        )
                        break
                else:
                    await ws.send_json({"type": "stt-vad-start", "timestamp": 100})
            elif etype == "audio-end":
                if self.mode == "accept":
                    await ws.send_json({"type": "stt-vad-end", "timestamp": 2500})
                break

        self.received_runs.append({"run_start": run_start, "pcm_bytes": pcm_total})
        await ws.close()
        return ws


class FakeWakeWordStudio:
    """In-memory fake WakeWordStudio clip receiver."""

    def __init__(self) -> None:
        self.fail_next = False
        self.uploads: list[dict[str, Any]] = []

    def create_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/api/wake_word_studio/api/clips/ping", self._ping)
        app.router.add_post("/api/wake_word_studio/api/clips", self._clips)
        return app

    async def _ping(self, _request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def _clips(self, request: web.Request) -> web.Response:
        if self.fail_next:
            self.fail_next = False
            return web.Response(text="server error", status=500)
        reader = await request.multipart()
        audio = b""
        meta: dict[str, Any] = {}
        while part := await reader.next():
            if part.name == "audio":
                audio = await part.read()
            elif part.name == "meta":
                meta = json.loads(await part.text())
        self.uploads.append({"audio": audio, "meta": meta})
        return web.json_response({"ok": True, "stored": "neu"})


async def _setup_stack(
    aiohttp_server,
    aiohttp_client,
    tmp_path: Path,
    yaml_text: str = "",
):
    upstream = FakeUpstream()
    wws = FakeWakeWordStudio()
    upstream_srv = await aiohttp_server(upstream.create_app())
    wws_srv = await aiohttp_server(wws.create_app())

    config_file = tmp_path / "config.yaml"
    config_file.write_text(yaml_text, encoding="utf-8")

    env = {
        "UPSTREAM_URL": f"http://{upstream_srv.host}:{upstream_srv.port}",
        "WAKEWORD_STUDIO_URL": f"http://{wws_srv.host}:{wws_srv.port}",
        "WAKEWORD_STUDIO_KEY": "test-key",
    }
    store = ConfigStore(config_file, env=env)
    proxy_app = build_app(store, enable_startup_ping=False)
    client = await aiohttp_client(proxy_app)
    return upstream, wws, config_file, proxy_app, client


async def _run_ha_interaction(
    client,
    *,
    satellite_id: str | None,
    wake_word_phrase: str | None,
    wake_word_audio_ms: int,
    pcm_ms: int = 2000,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    async with client.ws_connect("/run") as ws:
        await ws.send_json(
            {
                "type": "run-start",
                "satellite_id": satellite_id,
                "wake_word_phrase": wake_word_phrase,
                "wake_word_audio_ms": wake_word_audio_ms,
                "silence_seconds": 0.7,
            }
        )
        pcm = _make_pcm(pcm_ms)
        step = ms_to_bytes(200)
        for idx in range(0, len(pcm), step):
            await ws.send_bytes(pcm[idx : idx + step])
            await asyncio.sleep(0)
        await ws.send_json({"type": "audio-end"})

        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                events.append(json.loads(msg.data))
            elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR):
                break
    return events


async def test_health_and_info_hot_reload(aiohttp_server, aiohttp_client, tmp_path: Path) -> None:
    upstream, _, config_file, _, client = await _setup_stack(
        aiohttp_server,
        aiohttp_client,
        tmp_path,
        yaml_text="""
extra_wake_words:
  - id: okay_nabu
    phrase: okay nabu
  - id: hey_lumi
    phrase: hey lumi
""",
    )

    assert (await client.get("/health")).status == 200
    upstream.healthy = False
    assert (await client.get("/health")).status == 503

    info = await (await client.get("/info")).json()
    assert [w["id"] for w in info["wake_words"]] == [
        "okay_nabu",
        "hey_jarvis",
        "hey_mycroft",
        "hey_lumi",
    ]

    # Edit config.yaml without restarting proxy -> /info reflects update
    config_file.write_text(
        "extra_wake_words:\n  - id: hey_nova\n    phrase: hey nova\n", encoding="utf-8"
    )
    stat = config_file.stat()
    os.utime(config_file, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))

    info2 = await (await client.get("/info")).json()
    assert [w["id"] for w in info2["wake_words"]] == [
        "okay_nabu",
        "hey_jarvis",
        "hey_mycroft",
        "hey_nova",
    ]


async def test_accepted_rejected_and_multi_device_runs(
    aiohttp_server, aiohttp_client, tmp_path: Path
) -> None:
    upstream, wws, config_file, proxy_app, client = await _setup_stack(
        aiohttp_server,
        aiohttp_client,
        tmp_path,
        yaml_text="""
devices:
  assist_satellite.living_room_pe_assist_satellite:
    device: living_room_pe
    slot: "2"
extra_wake_words:
  - id: hey_lumi
    phrase: hey lumi
    model: hey_lumi_custom
""",
    )

    # 1. Accepted wake word on auto-mapped Voice PE
    events = await _run_ha_interaction(
        client,
        satellite_id="assist_satellite.kitchen_pe_assist_satellite",
        wake_word_phrase="okay nabu",
        wake_word_audio_ms=1500,
    )
    await _wait_for_uploads(proxy_app)

    assert [e["type"] for e in events] == ["wake-word-end", "stt-vad-start", "stt-vad-end"]
    assert events[0]["wake_word_output"]["wake_word_audio_ms"] == 1400
    assert len(wws.uploads) == 1
    up1 = wws.uploads[-1]
    assert up1["meta"]["device"] == "kitchen_pe"
    assert up1["meta"]["slot"] == "1"
    assert up1["meta"]["kind"] == "wake"
    assert up1["meta"]["model"] == "okay nabu"
    with wave.open(io.BytesIO(up1["audio"]), "rb") as wf:
        assert wf.getframerate() == SAMPLE_RATE
        assert bytes_to_ms(wf.getnframes() * 2) == 1400

    # 2. Rejected wake word (confusable) on explicitly mapped device + slot 2
    upstream.mode = "reject_confusable"
    events = await _run_ha_interaction(
        client,
        satellite_id="assist_satellite.living_room_pe_assist_satellite",
        wake_word_phrase="okay nabu",
        wake_word_audio_ms=1300,
    )
    await _wait_for_uploads(proxy_app)

    assert [e["type"] for e in events] == ["wake-word-rejected"]
    assert events[0]["wake_word_output"]["reason"] == "confusable"
    assert len(wws.uploads) == 2
    up2 = wws.uploads[-1]
    assert up2["meta"]["device"] == "living_room_pe"
    assert up2["meta"]["slot"] == "2"
    assert up2["meta"]["kind"] == "mistake"

    # 3. answered_elsewhere skipped by default
    upstream.mode = "answered_elsewhere"
    events = await _run_ha_interaction(
        client,
        satellite_id="assist_satellite.bedroom_pe_assist_satellite",
        wake_word_phrase="okay nabu",
        wake_word_audio_ms=1300,
    )
    await _wait_for_uploads(proxy_app)
    assert [e["type"] for e in events] == ["wake-word-rejected"]
    assert len(wws.uploads) == 2

    # 4. Button press (no wake word) skipped
    upstream.mode = "accept"
    events = await _run_ha_interaction(
        client,
        satellite_id="assist_satellite.kitchen_pe_assist_satellite",
        wake_word_phrase=None,
        wake_word_audio_ms=0,
    )
    await _wait_for_uploads(proxy_app)
    assert [e["type"] for e in events] == ["stt-vad-start", "stt-vad-end"]
    assert len(wws.uploads) == 2

    # 5a. Custom extra wake word uses model mapping on upload
    events = await _run_ha_interaction(
        client,
        satellite_id="assist_satellite.study_pe_assist_satellite",
        wake_word_phrase="hey lumi",
        wake_word_audio_ms=1200,
    )
    await _wait_for_uploads(proxy_app)
    assert [e["type"] for e in events] == ["wake-word-end", "stt-vad-start", "stt-vad-end"]
    assert len(wws.uploads) == 3
    assert wws.uploads[-1]["meta"]["device"] == "study_pe"
    assert wws.uploads[-1]["meta"]["model"] == "hey_lumi_custom"

    # 5b. WakeWordStudio returning HTTP 500 never interrupts HA <-> upstream interaction
    wws.fail_next = True
    events = await _run_ha_interaction(
        client,
        satellite_id="assist_satellite.study_pe_assist_satellite",
        wake_word_phrase="hey lumi",
        wake_word_audio_ms=1200,
    )
    await _wait_for_uploads(proxy_app)
    assert [e["type"] for e in events] == ["wake-word-end", "stt-vad-start", "stt-vad-end"]
    assert len(wws.uploads) == 3

    # 6. Enable answered_elsewhere via hot-reload
    config_file.write_text("capture:\n  answered_elsewhere: true\n", encoding="utf-8")
    stat = config_file.stat()
    os.utime(config_file, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000))
    upstream.mode = "answered_elsewhere"
    events = await _run_ha_interaction(
        client,
        satellite_id="assist_satellite.bedroom_pe_assist_satellite",
        wake_word_phrase="okay nabu",
        wake_word_audio_ms=1100,
    )
    await _wait_for_uploads(proxy_app)
    assert [e["type"] for e in events] == ["wake-word-rejected"]
    assert len(wws.uploads) == 4
    assert wws.uploads[-1]["meta"]["device"] == "bedroom_pe"
    assert wws.uploads[-1]["meta"]["kind"] == "wake"
