# WakeWordStudio PE Trainer (`voice-support-proxy`)

A lightweight WebSocket & HTTP proxy that sits in front of the official Open Home Foundation [Voice Support](https://github.com/OHF-Voice/app-voice-support) container (`app-voice-support-standalone`). It transparently forwards Home Assistant's Voice Support v1 protocol while asynchronously capturing wake-word audio clips—both confirmed wakes and second-opinion rejections—and submitting them to [WakeWordStudio](https://github.com/Wadim-dev/WakeWordStudio_ha) with per-device metadata.

Because the proxy is completely decoupled from `app-voice-support`, you can pull upstream Voice Support updates without rebuilding or forking the Kaldi/Parakeet image.

## How it works

```
┌──────────────────┐  HTTP / WebSocket (:10900)  ┌────────────────────┐     internal Docker net     ┌──────────────────────────────┐
│  Home Assistant  │ ──────────────────────────► │ voice-support-proxy │ ──────────────────────────► │ app-voice-support-standalone │
│ (Voice Support + │ ◄────────────────────────── │                    │ ◄────────────────────────── │   (Kaldi + Parakeet + VAD)   │
│  Voice PE sats)  │   verdicts & VAD events     └─────────┬──────────┘    verdicts & VAD events    └──────────────────────────────┘
└──────────────────┘                                       │
         ▲                                                 │ async POST /api/wake_word_studio/api/clips
         │                                                 │ (16 kHz mono WAV + device/slot/kind/model)
         └─────────────────────────────────────────────────┘
```

1. Home Assistant connects to `voice-support-proxy` on port `10900` instead of connecting directly to `app-voice-support`.
2. On `GET /info`, the proxy fetches the upstream wake word list, applies any configured exclusions (`exclude_wake_words`), and merges any custom `extra_wake_words`.
3. On `WS /run`, the proxy forwards `run-start`, raw 16 kHz 16-bit mono PCM audio, `audio-end`, and every response event (`wake-word-end`, `wake-word-rejected`, `stt-vad-start`, `stt-vad-end`) with zero added blocking.
4. Once upstream returns a wake-word verdict, the proxy slices the wake-word pre-roll (`0 .. wake_word_audio_ms`), wraps it in a 16 kHz mono RIFF WAV header, resolves the Home Assistant `satellite_id` to the corresponding ESPHome device node name, and uploads it in the background to WakeWordStudio's TECHO-compatible `/api/wake_word_studio/api/clips` endpoint:
   - `wake-word-end` → submitted as `kind: "wake"`
   - `wake-word-rejected` (`prefix`, `last`, `confusable`, etc.) → submitted as `kind: "mistake"`
   - `wake-word-rejected` with `reason: "answered_elsewhere"` → skipped by default (another satellite answered the same wake word; configurable via `capture.answered_elsewhere`)

## Quickstart (Docker Compose)

1. Copy the example environment and configuration files:

   ```sh
   cp .env.example .env
   mkdir -p config
   cp config.example.yaml config/config.yaml
   ```

2. Get your **Trainer / Device key** from WakeWordStudio in Home Assistant:
   - Open the **WakeWordStudio** panel in Home Assistant → **Settings** (or Trainer setup) and copy the trainer/device key.
   - Put your Home Assistant URL and key into `.env`:

     ```env
     WAKEWORD_STUDIO_URL=http://homeassistant.local:8123
     WAKEWORD_STUDIO_KEY=your-trainer-key-here
     ```

3. Start the stack:

   ```sh
   docker compose up -d
   ```

4. Point Home Assistant at the proxy:
   - Enable **Next-gen voice** in Home Assistant Labs if you haven't already.
   - In **Settings → Devices & services → Add integration → Voice Support** (or **Voice**), enter the Docker host's IP/hostname and port `10900`.
   - *(Running Home Assistant OS? See [Using this with Home Assistant OS (HAOS)](#using-this-with-home-assistant-os-haos) below—HAOS automatically tries to install its own local Voice Support app when you enable the Labs feature.)*

### Using this with Home Assistant OS (HAOS)

This stack runs both `app-voice-support-standalone` and `voice-support-proxy` on a separate Docker host—not on the Home Assistant device itself. On Home Assistant OS (HAOS), enabling **Next-gen voice** normally causes the Supervisor to automatically install and configure a local Voice Support app. To point HAOS at your Docker proxy instead:

1. **Start the Docker Compose stack first** on your Docker host so `voice-support-proxy` is already listening on port `10900`.
2. In Home Assistant, enable **Next-gen voice** under **Settings → System → Labs**.
3. **Disable/remove the auto-installed app right away:** As soon as the **Voice Support** app appears under **Settings → Apps** (or **Add-ons**), stop and disable/uninstall it *before* the integration finishes auto-configuring itself—the Supervisor-managed integration entry cannot be deleted once created. *(If it does auto-configure in time, turn **Next-gen voice** off in Labs to clear it and try again.)*
4. **Add the integration manually:** Go to **Settings → Devices & services → Add integration → Voice Support** (or **Voice**) and enter your Docker host's IP/hostname and port `10900`.

## Configuration & Hot-Reload

Editing `config/config.yaml` does **not** require rebuilding or restarting the proxy container—changes are automatically picked up on the next `GET /info` or `WS /run` connection. (Because `./config` is mounted as a directory, hot-reload works even with editors that write atomically by replacing the file's inode. If a syntax error is saved, the proxy logs an error and keeps using the previous valid configuration.)

### Device Mapping (Voice PE & ESPHome Satellites)

Home Assistant sends `satellite_id` as an entity ID (for example `assist_satellite.kitchen_pe_assist_satellite`), while WakeWordStudio identifies devices by their **ESPHome node name** (e.g. `kitchen_pe`, with hyphens converted to underscores).

By default, the proxy strips `assist_satellite.` from the front and `_assist_satellite` from the end and converts `-` / `.` to `_`. If a satellite's entity ID does not match its ESPHome node name—or if you want to assign it to WakeWordStudio slot `"2"`—add an explicit override under `devices:` in `config/config.yaml`:

```yaml
devices:
  assist_satellite.home_assistant_voice_09a1b2_assist_satellite: home_assistant_voice_09a1b2
  assist_satellite.living_room_voice:
    device: living_room_pe
    slot: "2"
```

Also ensure the device (or matching model name) is assigned to the corresponding word in WakeWordStudio; otherwise WakeWordStudio will return `"kein_wort"` and skip storing the clip.

### Custom / Extra Wake Words

Home Assistant only asks an ESPHome satellite to stream wake-word pre-roll audio when **every active wake word on that satellite is listed in Voice Support's `GET /info` response**.

Out of the box, `app-voice-support` verifies `okay_nabu`, `hey_jarvis`, and `hey_mycroft`. When you want to capture clips for a custom wake word without rebuilding the proxy image, add it to `extra_wake_words` in `config/config.yaml` (or set `EXTRA_WAKE_WORDS="hey lumi"` in `.env`):

```yaml
extra_wake_words:
  - id: hey_lumi
    phrase: hey lumi
    model: hey_lumi
```

The proxy refreshes `/info` automatically; in Home Assistant, the `voice_support` integration refreshes `/info` every 5 minutes (or immediately when reloaded).

> **Important caveat for pass-through custom wake words:** Advertising an extra wake word in `/info` tells Home Assistant to enable pre-roll streaming on satellites using that wake word (which lowers the satellite's on-device detection threshold). Unless upstream `app-voice-support` also has a Kaldi/CTC model compiled for that custom phrase, `app-voice-support` will immediately accept (`wake-word-end`) detections for it without second-opinion filtering.

## What clips are (and aren't) captured

- **Captured:** Confirmed wake triggers (`kind: "wake"`) and false triggers caught by Voice Support (`kind: "mistake"`). Because Home Assistant lowers the satellite's on-device threshold when Voice Support is enabled, borderline triggers are forwarded to the proxy and captured automatically when Voice Support rejects them.
- **Not captured:** Sounds that never reach the satellite's lowered on-device threshold (since the satellite never opens a pipeline run to Home Assistant).
- **Scores:** The Voice Support protocol does not carry microWakeWord probability scores or cutoffs, so WakeWordStudio stores these clips without `score`/`cutoff` values. Manual review, pre-review, and model training work normally.

## Local Development

```sh
uv venv --python 3.13 .venv
uv pip install --python .venv/Scripts/python.exe -e ".[dev]"
.venv/Scripts/pytest -v
.venv/Scripts/ruff check src tests
```

Run locally against an upstream Voice Support instance:

```sh
voice-support-proxy --config config.yaml --upstream-url http://localhost:10900 --port 10901
```
