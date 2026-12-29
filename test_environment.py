"""Local integration checks for Krypton's Windows development environment."""

import os
from pathlib import Path
import shutil
import subprocess
from uuid import uuid4

import pymupdf
import pytesseract
import redis
from alembic.migration import MigrationContext
from alembic.operations import Operations
from celery import Celery
from celery.contrib.testing.worker import start_worker
from docx import Document
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFont
from sqlalchemy import Column, Integer, URL, create_engine, text

REDIS_URL = "redis://127.0.0.1:56379/0"


def test_fastapi():
    app = FastAPI()

    @app.get("/health")
    def health():
        return {"ok": True}

    with TestClient(app) as client:
        response = client.get("/health")
        assert response.status_code == 200
        assert response.json() == {"ok": True}


def test_pdf(tmp_path):
    path = tmp_path / "sample.pdf"
    with pymupdf.open() as pdf:
        for label in ("First page", "Second page"):
            pdf.new_page().insert_text((72, 72), label)
        pdf.save(path)
    with pymupdf.open(path) as pdf:
        assert [(p.number + 1, p.get_text().strip()) for p in pdf] == [
            (1, "First page"),
            (2, "Second page"),
        ]


def test_docx(tmp_path):
    path = tmp_path / "sample.docx"
    document = Document()
    document.add_paragraph("Krypton document")
    document.save(path)
    assert Document(path).paragraphs[0].text == "Krypton document"


def test_ocr(tmp_path):
    if not shutil.which("tesseract"):
        pytesseract.pytesseract.tesseract_cmd = str(
            Path(os.environ["ProgramFiles"]) / "Tesseract-OCR" / "tesseract.exe"
        )
    path = tmp_path / "sample.png"
    image = Image.new("RGB", (900, 160), "white")
    font = ImageFont.truetype("arial.ttf", 72)
    ImageDraw.Draw(image).text((30, 30), "KRYPTON 123", fill="black", font=font)
    image.save(path)
    with Image.open(path) as saved:
        result = pytesseract.image_to_string(saved, lang="eng", config="--psm 7")
    assert result.strip() == "KRYPTON 123"


def test_postgres_and_alembic():
    env = Path(__file__).with_name(".env").read_text(encoding="utf-8")
    password = next(
        line.partition("=")[2]
        for line in env.splitlines()
        if line.startswith("POSTGRES_PASSWORD=")
    )
    url = URL.create(
        "postgresql+psycopg", username="krypton", password=password,
        host="127.0.0.1", port=55432, database="krypton",
    )
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            operations = Operations(MigrationContext.configure(connection))
            operations.create_table(
                "smoke_check", Column("id", Integer), prefixes=["TEMPORARY"]
            )
            connection.execute(text("INSERT INTO smoke_check VALUES (42)"))
            assert connection.scalar(text("SELECT id FROM smoke_check")) == 42
            operations.drop_table("smoke_check")
    finally:
        engine.dispose()


def test_redis():
    with redis.Redis.from_url(REDIS_URL) as client:
        key = f"smoke:{uuid4()}"
        assert client.set(key, "ok", ex=30)
        assert client.getdel(key) == b"ok"


def test_celery():
    app = Celery("smoke", broker=REDIS_URL, backend=REDIS_URL)
    app.conf.task_default_queue = f"smoke-{uuid4()}"
    app.conf.result_expires = 60

    @app.task
    def add(left, right):
        return left + right

    with start_worker(app, pool="solo", perform_ping_check=False):
        result = add.delay(20, 22)
        assert result.get(timeout=15) == 42
        result.forget()
    app.close()


def synthesize(path):
    subprocess.run([
        "powershell.exe", "-NoProfile", "-Command",
        "Add-Type -AssemblyName System.Speech; "
        "$voice = [System.Speech.Synthesis.SpeechSynthesizer]::new(); "
        "$voice.SelectVoice('Microsoft David Desktop'); "
        "$voice.SetOutputToWaveFile('speech.wav'); "
        "$voice.Speak('The quick brown fox jumps over the lazy dog.'); "
        "$voice.Dispose()",
    ], cwd=path.parent, check=True)


def test_video(tmp_path):

    speech = tmp_path / "speech.wav"
    video = tmp_path / "sample.mp4"
    audio = tmp_path / "audio.wav"
    frame = tmp_path / "frame.png"
    synthesize(speech)
    ffmpeg = shutil.which("ffmpeg") or str(
        Path(os.environ["LOCALAPPDATA"]) / "Microsoft/WinGet/Links/ffmpeg.exe"
    )
    command = [ffmpeg, "-loglevel", "error", "-nostdin"]
    subprocess.run(command + [
        "-f", "lavfi", "-i", "color=blue:size=320x240:rate=10",
        "-i", str(speech), "-shortest", "-c:v", "libx264", "-c:a", "aac", str(video),
    ], check=True)
    subprocess.run(command + [
        "-ss", "1", "-i", str(video), "-frames:v", "1", str(frame),
    ], check=True)
    with Image.open(frame) as image:
        assert image.size == (320, 240)
        assert image.getpixel((0, 0))[2] > 200
    subprocess.run(command + [
        "-i", str(video), "-vn", "-ar", "16000", "-ac", "1", str(audio),
    ], check=True)


def test_transcription(tmp_path):
    from faster_whisper import WhisperModel

    audio = tmp_path / "speech.wav"
    synthesize(audio)
    local_model = Path(__file__).parent / "models" / "tiny.en"
    model_name = str(local_model) if (local_model / "model.bin").is_file() else "tiny.en"
    model = WhisperModel(model_name, device="cpu", compute_type="int8")
    segments, info = model.transcribe(str(audio), language="en")
    segments = list(segments)
    transcript = " ".join(segment.text for segment in segments).lower()
    print(transcript)
    assert "fox" in transcript and "dog" in transcript
    assert all(0 <= s.start < s.end <= info.duration + 0.1 for s in segments)
