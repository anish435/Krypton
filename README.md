# Krypton

UH1 — Unified Multimodal Search and Indexing Engine

Part 1 covers adding and syncing sources (E1) and indexing content reliably (E2).

## Windows setup

Use 64-bit Python 3.13, Git, uv and Docker Desktop with the Linux engine and Compose v2. The smoke tests use Windows PowerShell and the Microsoft David Desktop English voice. Run the commands from the repository root in PowerShell.

Install missing command-line tools with WinGet. Open a new terminal after installation.

```powershell
winget install --id Gyan.FFmpeg.Essentials --exact
winget install --id UB-Mannheim.TesseractOCR --exact
```

Tesseract needs the English language pack. The tests look for the executables on PATH and fall back to the standard WinGet FFmpeg and Program Files Tesseract locations.

Create the virtual environment once and install the pinned packages.

```powershell
uv venv --python 3.13 .venv
uv pip sync requirements.txt --python .venv\Scripts\python.exe --only-binary :all:
uv pip check --python .venv\Scripts\python.exe
```

The direct dependencies are in `requirements.in`. To update the lock file after changing them, run the following command and repeat the sync and tests.

```powershell
uv pip compile requirements.in --python .venv\Scripts\python.exe --only-binary :all: --output-file requirements.txt
```

## Local services

Start Docker Desktop. Generate a password once in PowerShell 7 and keep the same .env file for the lifetime of the database volume.

```powershell
if (!(Test-Path .env)) {
    $password = [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(32))
    "POSTGRES_PASSWORD=$password" | Set-Content .env -Encoding utf8NoBOM
}
docker compose config --quiet
docker compose up -d --wait
docker compose ps
```

PostgreSQL listens on 127.0.0.1:55432 with database and user `krypton`. Redis listens on 127.0.0.1:56379. Both use named volumes. Run `docker compose down` to stop the services and retain their data.

## Smoke tests

```powershell
.venv\Scripts\python.exe -m pytest -v -s test_environment.py
```

The tests create temporary PDF, DOCX, PNG, MP4 and WAV files. They check FastAPI responses, page text, Word paragraphs, English OCR, video decoding, audio extraction and timestamped speech transcription. The first transcription downloads the Faster-Whisper tiny.en model to the Hugging Face cache unless a local model is already in `models/tiny.en`. Inference runs on the CPU with INT8 precision.

The database check uses SQLAlchemy and psycopg to apply Alembic operations to a temporary table. The Redis check writes and reads a short-lived key. A Celery worker with the solo pool consumes a task from a dedicated Redis queue and returns the result through Redis.

Keep credentials, model files, uploads and local data outside version control. Commit and push each completed milestone with a short descriptive message.
