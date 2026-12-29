"""Extract local visual and speech representations with version-bound checkpoints."""
import json
import math
import os
import shutil
import subprocess
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import func, select

from . import db, storage
from .db import File, Job, Segment, Version, Source
from .storage import InvalidFile

INTERVAL = 10


def binary(name: str) -> str:
    executable = shutil.which(name)
    if executable:
        return executable
    return str(Path(os.environ["LOCALAPPDATA"]) / "Microsoft/WinGet/Links" / (name + ".exe"))


def run(command: list[str]) -> bytes:
    result = subprocess.run(command, capture_output=True, timeout=30)
    if result.returncode:
        raise InvalidFile("Video decoding failed")
    return result.stdout


def probe(path: Path) -> tuple[float, bool]:
    raw = run([binary("ffprobe"), "-v", "error", "-show_entries",
               "format=duration:stream=codec_type,width,height", "-of", "json", str(path)])
    info = json.loads(raw)
    duration = float(info["format"]["duration"])
    streams = info["streams"]
    video = next((s for s in streams if s["codec_type"] == "video"), None)
    if (not video or not 0 < duration <= 3600
            or video["width"] * video["height"] > 16_000_000):
        raise InvalidFile("Missing video or media limits exceeded")
    return duration, any(s["codec_type"] == "audio" for s in streams)


def model():
    from faster_whisper import WhisperModel

    directory = Path(db.setting("KRYPTON_MODEL", "models/tiny.en"))
    if not (directory / "model.bin").is_file():
        raise InvalidFile("Install the local tiny.en model before processing audio")
    return WhisperModel(str(directory), local_files_only=True, device="cpu",
                        compute_type="int8", cpu_threads=2)


def decode(path: Path, start: float, end: float, speech) -> tuple[bytes, str]:
    command = [binary("ffmpeg"), "-v", "error", "-nostdin", "-threads", "2"]
    frame = run(command + ["-ss", str((start + end) / 2), "-i", str(path),
                           "-map", "0:v:0", "-frames:v", "1", "-vf",
                           "scale=768:768:force_original_aspect_ratio=decrease",
                           "-c:v", "png", "-f", "image2pipe", "pipe:1"])
    if not frame:
        raise InvalidFile("Missing representative frame")
    if speech is None:
        return frame, ""
    import numpy as np
    audio = run(command + ["-ss", str(start), "-i", str(path), "-t", str(end - start),
                           "-map", "0:a:0", "-ar", "16000", "-ac", "1", "-f", "f32le", "pipe:1"])
    samples = np.frombuffer(audio, dtype=np.float32)
    if not samples.size or np.max(np.abs(samples)) < 0.0001:
        return frame, ""
    parts, _ = speech.transcribe(samples, language="en",
                                 condition_on_previous_text=False)
    return frame, " ".join(part.text.strip() for part in parts)


def checkpoint(version: Version, token: UUID, number: int, start: float, end: float,
               frame: bytes, transcript: str) -> Segment:
    with db.Session.begin() as session:
        job = session.scalar(select(Job).where(
            Job.version_id == version.id, Job.attempt_id == token, Job.lease > func.now(),
            Job.state == "processing",
        ).with_for_update())
        item = session.get(File, version.file_id, with_for_update=True)
        if (not job or item.current != version.id or item.removed
                or not session.get(Source, item.source_id).connected):
            raise InvalidFile("Superseded video attempt")
        segment = Segment(version_id=version.id, ordinal=number, start=start, end=end,
                          transcript=transcript, thumbnail=uuid4())
        session.add(segment)
        session.flush()
        storage.save(segment.thumbnail, frame)
        return segment


def extract(version: Version, token: UUID) -> list[dict]:
    storage.read(version)
    path = storage.path(version.id)
    duration, has_audio = probe(path)
    with db.Session() as session:
        completed = {s.ordinal: s for s in session.scalars(
            select(Segment).where(Segment.version_id == version.id)
        )}
    speech = None
    units = []
    for number in range(math.ceil(duration / INTERVAL)):
        start = number * INTERVAL
        end = min(start + INTERVAL, duration)
        segment = completed.get(number)
        if segment is None:
            if has_audio and speech is None:
                speech = model()
            frame, transcript = decode(path, start, end, speech)
            segment = checkpoint(version, token, number, start, end, frame, transcript)
        if not 0 <= segment.start < segment.end <= duration:
            raise InvalidFile("Invalid video interval")
        units.append({"content": segment.transcript, "artifact": segment.thumbnail,
                      "representation": "video-frame-png-v1+tiny.en",
                      "location": {"segment_id": str(segment.id), "start": segment.start,
                                   "end": segment.end, "time_unit": "seconds"}})
    return units
