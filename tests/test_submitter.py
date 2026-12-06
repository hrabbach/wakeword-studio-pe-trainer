"""Unit tests for WakeWordStudioSubmitter."""

from __future__ import annotations

import io
import json
import wave
from pathlib import Path

import aiohttp
from aiohttp import web

from voice_support_proxy.audio import SAMPLE_RATE, ms_to_bytes
from voice_support_proxy.config import ConfigStore
from voice_support_proxy.submitter import (
    ClipPayload,
    WakeWordStudioSubmitter,
    resolve_clip_urls,
)


def _pcm(ms: int = 1000) -> bytes:
    return b"\x01\x00" * (ms_to_bytes(ms) // 2)


def test_resolve_clip_urls() -> None:
    assert resolve_clip_urls("http://ha.local:8123") == (
        "http://ha.local:8123/api/wake_word_studio/api/clips",
        "http://ha.local:8123/api/wake_word_studio/api/clips/ping",
    )
    assert resolve_clip_urls("http://ha.local:8123/api/wake_word_studio/") == (
        "http://ha.local:8123/api/wake_word_studio/api/clips",
        "http://ha.local:8123/api/wake_word_studio/api/clips/ping",
    )
    assert resolve_clip_urls("http://ha.local:8123/api/sprachmodell") == (
        "http://ha.local:8123/api/sprachmodell/api/clips",
        "http://ha.local:8123/api/sprachmodell/api/clips/ping",
    )
    assert resolve_clip_urls("http://ha.local:8123/api/sprachmodell/clips") == (
        "http://ha.local:8123/api/sprachmodell/clips",
        "http://ha.local:8123/api/sprachmodell/clips/ping",
    )


async def test_submitter_ping_and_multipart_upload(aiohttp_server) -> None:
    received: list[dict] = []

    async def handle_ping(request: web.Request) -> web.Response:
        if request.headers.get("Authorization") != "Bearer secret-key":
            return web.json_response({"ok": False, "error": "falscher_schluessel"}, status=403)
        return web.json_response({"ok": True})

    async def handle_clips(request: web.Request) -> web.Response:
        if request.headers.get("Authorization") != "Bearer secret-key":
            return web.json_response({"ok": False, "error": "falscher_schluessel"}, status=403)
        reader = await request.multipart()
        audio_bytes = b""
        meta = {}
        while part := await reader.next():
            if part.name == "audio":
                audio_bytes = await part.read()
            elif part.name == "meta":
                meta = json.loads(await part.text())
        received.append({"audio": audio_bytes, "meta": meta})
        return web.json_response({"ok": True, "stored": "neu"})

    app = web.Application()
    app.router.add_get("/api/wake_word_studio/api/clips/ping", handle_ping)
    app.router.add_post("/api/wake_word_studio/api/clips", handle_clips)
    server = await aiohttp_server(app)
    base_url = f"http://{server.host}:{server.port}"

    store = ConfigStore(
        env={
            "WAKEWORD_STUDIO_URL": base_url,
            "WAKEWORD_STUDIO_KEY": "secret-key",
        }
    )

    async with aiohttp.ClientSession() as session:
        submitter = WakeWordStudioSubmitter(session, store)
        assert await submitter.ping() is True

        result = await submitter.submit(
            ClipPayload(
                device="kitchen_pe",
                slot="1",
                kind="wake",
                model="okay nabu",
                at="2026-12-06T14:00:00+00:00",
                pcm=_pcm(1200),
                satellite_id="assist_satellite.kitchen_pe",
                reason=None,
            )
        )
        assert result == "neu"

    assert len(received) == 1
    item = received[0]
    assert item["meta"]["device"] == "kitchen_pe"
    assert item["meta"]["slot"] == "1"
    assert item["meta"]["kind"] == "wake"
    assert item["meta"]["model"] == "okay nabu"
    assert item["meta"]["at"] == "2026-12-06T14:00:00+00:00"
    assert item["meta"]["name"].startswith("wake_")

    with wave.open(io.BytesIO(item["audio"]), "rb") as wf:
        assert wf.getframerate() == SAMPLE_RATE
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getnframes() == int(1.2 * SAMPLE_RATE)


async def test_submitter_handles_errors_dry_run_and_local_save(
    aiohttp_server, tmp_path: Path
) -> None:
    async def handle_ping(_request: web.Request) -> web.Response:
        return web.json_response({"ok": False, "error": "falscher_schluessel"}, status=403)

    async def handle_clips(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "stored": "kein_wort"})

    app = web.Application()
    app.router.add_get("/api/wake_word_studio/api/clips/ping", handle_ping)
    app.router.add_post("/api/wake_word_studio/api/clips", handle_clips)
    server = await aiohttp_server(app)
    base_url = f"http://{server.host}:{server.port}"

    async with aiohttp.ClientSession() as session:
        # 403 ping & kein_wort upload
        store = ConfigStore(
            env={
                "WAKEWORD_STUDIO_URL": base_url,
                "WAKEWORD_STUDIO_KEY": "bad-key",
                "WAKEWORD_STUDIO_SAVE_LOCAL_DIR": str(tmp_path),
            }
        )
        submitter = WakeWordStudioSubmitter(session, store)
        assert await submitter.ping() is False
        assert (
            await submitter.submit(
                ClipPayload(
                    device="study_pe",
                    slot="1",
                    kind="mistake",
                    model="okay nabu",
                    at="2026-12-06T14:00:00+00:00",
                    pcm=_pcm(800),
                    reason="confusable",
                )
            )
            == "kein_wort"
        )
        saved_wavs = list((tmp_path / "study_pe").glob("*.wav"))
        saved_jsons = list((tmp_path / "study_pe").glob("*.json"))
        assert len(saved_wavs) == 1 and len(saved_jsons) == 1

        # Dry run skips HTTP upload
        dry_store = ConfigStore(
            env={
                "WAKEWORD_STUDIO_URL": "http://127.0.0.1:1",
                "WAKEWORD_STUDIO_KEY": "k",
                "WAKEWORD_STUDIO_DRY_RUN": "true",
            }
        )
        dry_submitter = WakeWordStudioSubmitter(session, dry_store)
        assert (
            await dry_submitter.submit(
                ClipPayload(
                    device="study_pe",
                    slot="1",
                    kind="wake",
                    model="okay nabu",
                    at="2026-12-06T14:00:00+00:00",
                    pcm=_pcm(500),
                )
            )
            == "dry_run"
        )

        # Unreachable endpoint does not raise
        unreachable_store = ConfigStore(
            env={
                "WAKEWORD_STUDIO_URL": "http://127.0.0.1:1",
                "WAKEWORD_STUDIO_KEY": "k",
                "WAKEWORD_STUDIO_TIMEOUT": "0.5",
            }
        )
        unreachable_submitter = WakeWordStudioSubmitter(session, unreachable_store)
        assert (
            await unreachable_submitter.submit(
                ClipPayload(
                    device="study_pe",
                    slot="1",
                    kind="wake",
                    model="okay nabu",
                    at="2026-12-06T14:00:00+00:00",
                    pcm=_pcm(500),
                )
            )
            is None
        )
