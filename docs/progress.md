# Part 1 verification

## Phase 1

US01, US02, US03, US07 and US08 cover 10 criteria and 15 scenarios. The local exact-match adapter exercises the US04 dependency. See the traceability register for individual criteria. Added the API, local storage, extraction, service and worker modules, initial migration, demo, test fixtures and core integration tests.

Five tests passed in 6.48 seconds with PostgreSQL. The loopback demo returned two queued job IDs, then two ready results for sliding window. The PDF was on physical page 7 and the TXT match was in Section 2 at [10, 24). The test suite also exercised concurrent retries, expired claims and workspace isolation.

Run the README demo and pytest tests/test_core.py. The next phase adds batches, queue controls and the development UI. The team search, authentication and worker integrations remain pending.

## Phase 2

US33–US38 and US45–US50 cover 24 criteria and 24 scenarios. Added batch migration 002, receipts, upload cancellation, source renaming, replacement and queue controls, a development page and tests/test_sprint.py. The first run exposed a foreign key ordering problem when replacing locked PDFs. Inserting the version before moving the current pointer fixed it. The final core and Sprint 1 run passed 13 tests in 18.03 seconds, including a real Chrome preview and a paused HTTP transfer.

Run pytest tests and use the development interface in the README. The team frontend remains pending. Next comes monitored synchronization.

## Phase 3

US11–US13 and US39–US44 cover 18 criteria and 22 scenarios. Added migration 003, sync.py, connector routes and controls, settings and tests/test_sync.py. Seven synchronization tests passed in 8.95 seconds. The combined synchronization and Sprint 1 suite passed 15 tests in 20.48 seconds. Tested a partial scan failure, concurrent scans, a renamed file with a reused path and a stale worker.

Configure an approved root as in the README, preview and connect a folder, then request a scan. US13 verifies the shared visibility contract and exact adapter. Semantic retrieval and the production viewer remain external. Next comes advanced extraction and checkpoint recovery.

## Phase 4

US14, US17 and US51–US54 cover 12 criteria and 13 scenarios. Added migration 004, document and media extractors, the thumbnail API, version-bound video checkpoints, worker checks and tests/test_media.py. Added boundary tests in tests/test_units.py and extended the core and synchronization tests.

The first media run found a stale attempt decoding after replacement and transcription of silent intervals. The worker now checks the version before decoding and the transcriber skips silent samples. Six media tests passed in 16.85 seconds. The final run of python -m pytest -q tests test_environment.py passed 47 tests in 58.38 seconds, including nine environment checks. Alembic reported no schema drift and uv verified 73 compatible packages.

The silent 120-second fixture yielded 12 visual units. The phrase at second 42 appeared in the 40–50 second segment. After interruption at checkpoint four, only the six remaining intervals were decoded. Replacing the video discarded its old checkpoints. The OCR fixture returned token bucket on page 3, and the DOCX hit had the heading path Lab B / Results.

Run the README setup, demo and full suite. The next milestone is team integration. US08, US13, US14 and US53 need the other workstreams for end-to-end verification. The team must still review the change, run shared-build CI and attach evidence in OpenProject. AI assistance was used for implementation and tests. Verification used a local PostgreSQL instance, real HTTP requests, Chrome, the native extraction tools and local model inference.

## E1 follow-up

The [scenario matrix and verification report](e1.md) supersede earlier E1 counts. The local baseline passed 48 tests. The final suite passed 74, including the local semantic and saved-result deletion checks. All 36 E1 scenarios passed. Full prerequisite verification and team acceptance remain open.

## E2 verification

The [E2 report](e2.md) records 35 passing scenarios, 29 passing criteria and 11 verified stories. The 120-operation queue model and 120 race repetitions passed. Exact transcript search now tolerates sentence capitalization. Late cancellation returns the terminal job state with a message. A worker interrupted after four checkpoints resumed at the fifth interval.

Visual search and the full PDF viewer remain open prerequisites. The team still needs review, CI, shared-build verification and OpenProject evidence.

## E3 verification

The [E3 report](e3.md) records 33 passing scenarios, 28 passing criteria and seven stories with verified prerequisites. The local search paths cover literal and fuzzy text, source-specific glossaries, semantic retrieval, OCR and speech. Hybrid rankings preserve distinct units and report unavailable methods. The image and reference search adapters still need the local CLIP models and labelled retrieval checks. E4 and E5 dependencies and team sign-off remain open.
