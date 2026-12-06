"""Unit tests for PCM audio utilities and AudioCaptureBuffer."""

from __future__ import annotations

import io
import wave

from voice_support_proxy.audio import (
    BYTE_RATE,
    SAMPLE_CHANNELS,
    SAMPLE_RATE,
    SAMPLE_WIDTH,
    AudioCaptureBuffer,
    bytes_to_ms,
    ms_to_bytes,
    pcm_to_wav,
)


def test_ms_and_bytes_conversions() -> None:
    assert ms_to_bytes(0) == 0
    assert ms_to_bytes(-50) == 0
    assert ms_to_bytes(1000) == BYTE_RATE
    # 1 ms = 32 bytes (16 samples * 2 bytes)
    assert ms_to_bytes(1) == 32
    # Fractional ms rounds down to a whole 16-bit sample (multiple of 2)
    assert ms_to_bytes(0.05) == 0
    assert ms_to_bytes(1.03) % SAMPLE_WIDTH == 0

    assert bytes_to_ms(0) == 0
    assert bytes_to_ms(-10) == 0
    assert bytes_to_ms(BYTE_RATE) == 1000
    assert bytes_to_ms(16000) == 500


def test_pcm_to_wav_header_and_alignment() -> None:
    pcm = b"\x01\x02" * 1600  # 100 ms
    wav_bytes = pcm_to_wav(pcm)
    assert wav_bytes[:4] == b"RIFF"

    with wave.open(io.BytesIO(wav_bytes), "rb") as reader:
        assert reader.getnchannels() == SAMPLE_CHANNELS
        assert reader.getsampwidth() == SAMPLE_WIDTH
        assert reader.getframerate() == SAMPLE_RATE
        assert reader.readframes(reader.getnframes()) == pcm

    # Trailing odd byte is safely dropped instead of raising wave.Error
    odd_wav = pcm_to_wav(pcm + b"\xff")
    with wave.open(io.BytesIO(odd_wav), "rb") as reader:
        assert reader.readframes(reader.getnframes()) == pcm


def test_audio_capture_buffer_cap_and_slice() -> None:
    buf = AudioCaptureBuffer(max_bytes=ms_to_bytes(100))
    chunk = b"\xaa\xbb" * 1000  # 2000 bytes
    buf.append(chunk)
    buf.append(chunk)

    assert len(buf) == ms_to_bytes(100)  # 3200 bytes
    assert buf.total_received_bytes == 4000
    assert len(buf.slice_ms(50)) == ms_to_bytes(50)
    assert len(buf.slice_ms(150)) == ms_to_bytes(100)
