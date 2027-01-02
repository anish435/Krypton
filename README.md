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
## Part 1 local ingestion

The complete test suite requires a local minishlab/potion-multilingual-128M snapshot containing `tokenizer.json` and `onnx/model.onnx`. Set `KRYPTON_EMBEDDINGS` to its directory before running the suite or starting the API for semantic search. See [E1 verification](docs/e1.md) for the tested revision and commands. Exact search works independently.

Start the services above. Add a private token to the existing .env once using PowerShell 7. Keep the existing database password. See .env.example for optional settings.

```powershell
if (!(Select-String -Path .env -Pattern '^KRYPTON_TOKEN=' -Quiet)) {
    $token = [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(32))
    Add-Content .env "KRYPTON_TOKEN=$token" -Encoding utf8NoBOM
}
.venv\Scripts\python.exe -m alembic upgrade head
.venv\Scripts\python.exe -m krypton.demo
.venv\Scripts\python.exe -m pytest tests -q
```

The demo starts a temporary loopback server, uploads a real TXT and seven-page PDF to a new persistent source, and runs the worker in separate processes. Use an idle queue for the demo. Tests use an isolated PostgreSQL schema and temporary storage.

Run the API and worker in separate terminals from the root.

```powershell
.venv\Scripts\python.exe -m uvicorn krypton.api:app --host 127.0.0.1 --port 8000
.venv\Scripts\python.exe -m krypton.worker
```

Open http://127.0.0.1:8000/docs and use Authorize with the local token. The API accepts raw bytes. Example PowerShell requests with a token already loaded into $token.

```powershell
$headers = @{Authorization="Bearer $token"}
$base = "http://127.0.0.1:8000"
$source = Invoke-RestMethod "$base/sources" -Method Post -Headers $headers -ContentType application/json -Body '{"name":"Course A"}'
$upload = Invoke-RestMethod "$base/sources/$($source.id)/files?name=notes.txt" -Method Put -Headers $headers -ContentType application/octet-stream -Body ([Text.Encoding]::UTF8.GetBytes("Section 2`nsliding window"))
Invoke-RestMethod "$base/jobs/$($upload.job_id)" -Headers $headers
Invoke-RestMethod "$base/units?source_id=$($source.id)&exact=sliding%20window" -Headers $headers
```

See [architecture](docs/architecture.md), [traceability](docs/traceability.md) and [phase reports](docs/progress.md).

## Development interface

With the API and worker running, open http://127.0.0.1:8000 and enter the local token. Create a source, preview files, remove unwanted items, then upload. The batch ID reopens the receipt. Refresh jobs to see current states and use the queued or failed job controls. The browser test needs installed Google Chrome and Playwright from the pinned requirements.

Use **Search indexed content** to find an exact phrase across all ready sources. Choose a mode for keywords, nearby terms, filenames, fuzzy search, image labels, speech, semantic or combined retrieval. Document matching is case-sensitive. Video transcripts ignore case because speech recognition supplies sentence capitalization. Results show the passage, filename, source and available location. Use **Load more** for additional matches. **Semantic** searches indexed text with the configured local model. **Save** keeps one result reference in the browser. **Open saved result** retrieves its current passage or indicates that the source or version is missing.

Use `GET /units?semantic=sliding%20window` or `GET /units?exact=sliding%20window`. Supply one nonblank phrase, up to 500 characters. Both modes support optional `source_id`, `kind`, `offset` and `limit`. Omitting both phrases lists ready units. An unavailable model returns 503 for semantic queries. The client can switch to Exact with the same text.

The upload cap defaults to 10 MiB per file and passages default to 100 words. Set KRYPTON_LIMIT_BYTES and KRYPTON_CHUNK_WORDS in the environment of both processes to change them. Batch transfers are bounded in memory and use separate requests. A cancelled transfer cannot create a job. Use PUT /jobs/{id}/replacement with raw bytes for an unlocked replacement. A cancellation after completion returns the final job state with `message` set to `Job already finished`.

For explicit modes use `GET /units?mode=keywords&q=flow%20control`. The [E3 report](docs/e3.md) lists the options, score rules, prerequisites and examples. Apply migration 005 for source-specific glossaries. Visual and reference search require a local CLIP snapshot configured via KRYPTON_CLIP. Combined results include notices when a model is unavailable.

## Local folder connector

Set KRYPTON_FOLDER_ROOT to a dedicated absolute directory approved for indexing. Use the same setting for the API and worker. The connector is disabled without it. Enter a relative folder or . in the development page, preview, then connect using the source name above. The worker scans active folders every 60 seconds by default. Change KRYPTON_SCAN_SECONDS to adjust the interval. Manual sync runs immediately and reports a concurrent scan as scanning.

Use GET /folders/preview?folder=notes before POST /folders with a name and relative folder. For initial exclusions, repeat the exclusions query parameter in the preview and supply the same relative paths as an exclusions array when connecting. PATCH /sources/{id}/monitor sets paused or exclusions. POST /sources/{id}/sync starts a scan. DELETE /sources/{id}/monitor?confirm=true disconnects a source. File snapshots stay in local storage. The connector detects a rename only with a unique filesystem identity and matching digest. Ambiguous moves are treated as new files. Failed scans keep the last complete inventory.

## Document and media processing

Submit TXT, PDF, DOCX, JPEG, PNG, MP4 or MOV with the same raw-byte upload API. The worker uses English Tesseract on image-only PDF pages and preserves text-layer pages without OCR duplication. DOCX offsets count Unicode characters in the paragraph stream joined by one newline. Heading paths use Word Heading 1–9 styles. PDF offsets are page-local.

Use GET /units?source_id={id}&limit=100&offset=0 to consume published units. Advance the offset until an empty page. Recheck GET /units/{unit_id}?version_id={version_id} before displaying a cached result. Images and video segments provide a PNG at GET /units/{unit_id}/thumbnail?version_id={version_id}. A missing or obsolete version returns 404.

Speech processing requires the local Systran faster-whisper-tiny.en model. The worker loads it from models/tiny.en or KRYPTON_MODEL and runs CPU inference offline. For a fresh install, acquire the model once with the following command before starting the worker.

```powershell
.venv\Scripts\python.exe -c "from huggingface_hub import snapshot_download; snapshot_download('Systran/faster-whisper-tiny.en', revision='0d3d19a32d3338f10357c0889762bd8d64bbdeba', local_dir='models/tiny.en', allow_patterns=['config.json','tokenizer.json','vocabulary.txt','model.bin'])"
.venv\Scripts\python.exe -m pytest -q tests test_environment.py
```

Videos use ten-second intervals with a representative frame at each midpoint. A silent interval has an empty transcript and a visual representation. The worker checkpoints each completed interval and publishes all units together. A worker restart can reclaim an abandoned job after the 315-second lease expires. The extraction subprocess has a 300-second deadline. A timeout leaves completed checkpoints available for retry.

## Limits and integration status

The local interface uses a single workspace and bearer token. It is intended for a trusted loopback environment. The team must integrate account authorization, the production frontend, production ranking, semantic and visual retrieval, and shared worker orchestration. The [E2 verification report](docs/e2.md) records the local checks and open dependencies. Video frames are available to the optional visual search adapter. Standalone images also support printed-label search. The local visual model still requires verification.

The default 10 MiB upload cap also applies to monitored files. Large videos may need a higher configured cap or multiple attempts. Speech is English-only and words across interval boundaries can be missed. DOCX extraction covers body paragraphs, not tables or headers. The connector assumes a trusted local root and excludes links. The system retains old snapshots and derived files on disk. Storage reclamation and production access control remain pending.
