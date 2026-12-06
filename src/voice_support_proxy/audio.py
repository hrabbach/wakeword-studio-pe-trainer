"""PCM audio utilities and bounded capture buffer for Voice Support Proxy."""

from __future__ import annotations

import io
import wave

SAMPLE_RATE = 16000
SAMPLE_WIDTH = 2
SAMPLE_CHANNELS = 1
BYTE_RATE = SAMPLE_RATE * SAMPLE_WIDTH * SAMPLE_CHANNELS

MIN_WAV_BYTES = 1000
MAX_WAV_BYTES = 2 * 1024 * 1024


def ms_to_bytes(ms: float) -> int:
    """Convert milliseconds to byte offset, rounded down to a whole 16-bit sample."""
    if ms <= 0:
        return 0
    return int(ms * BYTE_RATE / 1000) // SAMPLE_WIDTH * SAMPLE_WIDTH


def bytes_to_ms(num_bytes: int) -> int:
    """Convert a PCM byte count into integer milliseconds."""
    if num_bytes <= 0:
        return 0
    return int(num_bytes * 1000 / BYTE_RATE)


def pcm_to_wav(pcm: bytes) -> bytes:
    """Wrap raw 16 kHz, 16-bit mono PCM bytes in a standard RIFF WAV container."""
    aligned_len = len(pcm) - (len(pcm) % SAMPLE_WIDTH)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav_file:
        wav_file.setnchannels(SAMPLE_CHANNELS)
        wav_file.setsampwidth(SAMPLE_WIDTH)
        wav_file.setframerate(SAMPLE_RATE)
        wav_file.writeframes(pcm[:aligned_len])
    return buf.getvalue()


class AudioCaptureBuffer:
    """Bounded PCM byte buffer capturing the start of a Voice Support run."""

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max(0, max_bytes)
        self._buffer = bytearray()
        self.total_received_bytes = 0

    def append(self, chunk: bytes) -> None:
        """Append PCM audio up to ``max_bytes``, ignoring any excess."""
        if not chunk:
            return
        self.total_received_bytes += len(chunk)
        room = self.max_bytes - len(self._buffer)
        if room > 0:
            self._buffer.extend(chunk[:room])

    def slice_ms(self, end_ms: int) -> bytes:
        """Return captured PCM bytes from 0 up to ``end_ms`` (or all captured if shorter)."""
        target_bytes = ms_to_bytes(end_ms)
        return bytes(self._buffer[:target_bytes])

    def __len__(self) -> int:
        return len(self._buffer)
