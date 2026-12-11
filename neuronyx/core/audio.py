"""Audio helpers: WAV validation (voice-clone samples) and tiny WAV synthesis."""

from __future__ import annotations

import io
import math
import struct
import wave
from dataclasses import dataclass


class AudioError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class WavInfo:
    seconds: float
    sample_rate: int
    channels: int
    sample_width: int
    frames: int
    peak: float


def inspect_wav(data: bytes) -> WavInfo:
    try:
        with wave.open(io.BytesIO(data), "rb") as wav:
            frames = wav.getnframes()
            rate = wav.getframerate()
            channels = wav.getnchannels()
            width = wav.getsampwidth()
            raw = wav.readframes(min(frames, rate * 30))
    except (wave.Error, EOFError, struct.error) as exc:
        raise AudioError(f"not a valid PCM WAV file: {exc}") from exc
    if rate < 8000 or rate > 192000:
        raise AudioError("unsupported sample rate")
    if channels not in (1, 2) or width not in (1, 2, 3, 4):
        raise AudioError("unsupported WAV layout")
    peak = 0.0
    if width == 2 and raw:
        count = len(raw) // 2
        step = max(1, count // 20000)
        values = struct.unpack(f"<{count}h", raw[: count * 2])
        peak = max(abs(values[index]) for index in range(0, count, step)) / 32768.0
    return WavInfo(frames / float(rate), rate, channels, width, frames, peak)


def validate_voice_sample(data: bytes, min_s: float, max_s: float) -> WavInfo:
    info = inspect_wav(data)
    if info.seconds < min_s:
        raise AudioError(f"voice sample is {info.seconds:.1f}s - record at least {min_s:.0f} seconds")
    if info.seconds > max_s:
        raise AudioError(f"voice sample is {info.seconds:.1f}s - keep it under {max_s:.0f} seconds")
    if info.sample_width == 2 and info.peak < 0.01:
        raise AudioError("voice sample is silent")
    return info


def synth_tone(seconds: float = 0.6, freq: float = 440.0, rate: int = 24000, volume: float = 0.25) -> bytes:
    """Short sine tone as WAV bytes (used by the offline mock TTS and tests)."""
    frames = int(seconds * rate)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        samples = bytearray()
        for index in range(frames):
            envelope = min(1.0, index / (rate * 0.02), (frames - index) / (rate * 0.02))
            value = int(32767 * volume * envelope * math.sin(2 * math.pi * freq * index / rate))
            samples += struct.pack("<h", value)
        wav.writeframes(bytes(samples))
    return buf.getvalue()
