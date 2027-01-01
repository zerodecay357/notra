"""Local speech-to-text with faster-whisper (CPU, no API key needed)."""

from __future__ import annotations

import os
import threading
import wave
from pathlib import Path
from typing import Callable

from . import config

_model = None
_model_key: tuple[str, str, int] | None = None
_model_lock = threading.Lock()


def _resolve_cpu_threads(setting: str) -> int:
    """0 (the default) means auto: all cores but one, so the OS/UI stays
    responsive during a live recording. A positive value pins the exact
    thread count ctranslate2 uses to decode one file — this is the "how
    many cores" the user gets to choose in Settings."""
    try:
        threads = int(setting)
    except (TypeError, ValueError):
        threads = 0
    if threads > 0:
        return threads
    cores = os.cpu_count() or 1
    return max(1, cores - 1)


def _load_model(size: str, compute_type: str, cpu_threads: int):
    global _model, _model_key
    with _model_lock:
        key = (size, compute_type, cpu_threads)
        if _model is not None and _model_key == key:
            return _model
        from faster_whisper import WhisperModel

        _model = WhisperModel(
            size, device="cpu", compute_type=compute_type, cpu_threads=cpu_threads
        )
        _model_key = key
        return _model


def _load_wav(path: Path):
    """Samples of the 16 kHz mono WAV media.to_wav() made, as Whisper wants them.

    Passing a path instead makes faster-whisper decode it through PyAV, whose
    newer releases it is incompatible with (open() rejects metadata_errors)."""
    import numpy as np

    with wave.open(str(path), "rb") as wav:
        pcm = wav.readframes(wav.getnframes())
    return np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0


def transcribe(
    wav_path: Path,
    duration: float,
    on_progress: Callable[[float], None] | None = None,
) -> dict:
    """Return {text, language, segments:[{start,end,text}]}."""
    settings = config.load_settings()
    size = settings.get("WHISPER_MODEL") or "small"
    compute_type = settings.get("WHISPER_COMPUTE") or "int8"
    language = settings.get("WHISPER_LANGUAGE") or None
    cpu_threads = _resolve_cpu_threads(settings.get("WHISPER_CPU_THREADS", "0"))

    model = _load_model(size, compute_type, cpu_threads)

    segment_iter, info = model.transcribe(
        _load_wav(wav_path),
        language=language,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 700},
        beam_size=5,
        condition_on_previous_text=False,
    )

    total = duration or getattr(info, "duration", 0) or 0
    segments: list[dict] = []
    parts: list[str] = []

    for seg in segment_iter:
        text = seg.text.strip()
        if not text:
            continue
        segments.append({"start": round(seg.start, 2), "end": round(seg.end, 2), "text": text})
        parts.append(text)
        if on_progress and total:
            on_progress(min(1.0, seg.end / total))

    if on_progress:
        on_progress(1.0)

    return {
        "text": " ".join(parts).strip(),
        "language": getattr(info, "language", "") or "",
        "segments": segments,
    }


def format_transcript(segments: list[dict]) -> str:
    """Timestamped transcript — gives Claude anchors for the lecture timeline."""
    lines = []
    for seg in segments:
        minutes, seconds = divmod(int(seg["start"]), 60)
        lines.append(f"[{minutes:02d}:{seconds:02d}] {seg['text']}")
    return "\n".join(lines)
