# Krypton Part 1

## Delivery order

1. US01, US02, US03, US07 and US08 establish the upload, extraction, publication and recovery path.
2. US33–US38 and US45–US50 extend batches, source management, text handling and queue controls.
3. US11–US13 and US39–US44 add local folder monitoring and version reconciliation.
4. US14, US17 and US51–US54 add document, image and video processing.

The [traceability register](traceability.md) follows the original priorities and prerequisites. Each phase needs passing tests before the next. The [API](../krypton/api.py) and [worker](../krypton/worker.py) run as separate processes on one machine. PostgreSQL owns the queue and metadata. Local storage holds immutable bytes under generated IDs.

## Schema and invariants

| Entity | Ownership and purpose |
|---|---|
| Source | Workspace-scoped collection with a unique label, manual or monitored origin, settings and scan state. |
| File | Immutable identity within a source. Its current version pointer and removal flag control visibility. |
| Version | Immutable snapshot with SHA-256, filename, length, format and storage key. |
| Batch and receipt | Source-scoped submission and per-file outcome, including rejection or cancellation. |
| Job and attempt | One job per version, ordered by urgency and arrival. Each claim has a distinct attempt identity. |
| Unit | Version-scoped text or visual content, ordinal, typed location and representation. |
| Segment and checkpoint | Version-scoped video interval and completed processing record. |
| Scan | Source-scoped record of a successful, failed or active inventory pass. |

The publication boundary is a transaction. A consumer may read only units of a current, ready version from an active file and connected source in its authorized workspace. Recheck the same predicate when opening a saved reference. Invalidate a file's old version when an edit is detected. A late worker must verify both its attempt and the current version before publishing.

## Integration contracts

- **Part 2** consumes published units with workspace, source, file, version and unit IDs, filename, type, content, representation and location. A PDF page is physical and one-based. Character ranges are zero-based, half-open Unicode code point offsets in the decoded text or extracted document stream. Video times are seconds, with start inclusive and end exclusive. Search ranking and semantic retrieval belong to Part 2. The local E1 adapter checks visibility and location for both literal and optional semantic text queries.
- **Part 3** owns authentication and the production UI. The local API uses a single configured workspace and a private bearer token. Every request checks scope before looking up content. A missing or superseded reference returns an unavailable response. The development interface is for loopback use.
- **Part 4** can run workers against the PostgreSQL queue. A job moves from queued to processing to ready or failed. A queued job can be cancelled. A failed job can be retried with a new attempt. An abandoned attempt can be reclaimed after its lease expires. PostgreSQL row locks serialize retries and publication. A worker must never publish using an expired or superseded claim.

These are proposed contracts for integration. US08 depends on US04, US13 on US05 and both search modes, US14 on US05, and US53 on US16. Contract checks cover the local boundaries until the other teams connect their services.

## E1 consistency boundaries

Batch uploads receive bytes before taking the receipt lock. A cancellation that wins the lock prevents job creation. A cancellation after publication of the receipt returns the committed outcome. Transfer database work runs off the ASGI event loop. The submission savepoint lets a storage exception produce a durable rejection. Rollback discards new snapshots from the failed submission or scan. A process killed between writing bytes and committing can still leave unreachable files.

The initial exclusions are validated and saved with the source before its first scan. A transaction advisory lock prevents overlapping scheduled and manual scans. The source row serializes pause and disconnect against reconciliation. A failed listing never reaches removal. Only a complete inventory can mark a file removed.

Exact and semantic search share `service.published()`. The optional local Potion model embeds current text in batches of 128 on CPU. Cosine scores at least 0.20 qualify, with unit UUID breaking ties. The threshold is a local fixture choice. The API rechecks selected IDs against the publication predicate after inference. Concurrent changes can shorten a page. Only model state is cached. Each query scans eligible text, so cost grows with collection size.

Save stores one unit/version UUID pair in browser local storage. Open resolves both under the current bearer token and workspace. A missing or superseded result clears the passage and offers a new search. Previously displayed text can remain on screen until refresh or another search after an external scan. Reopening always checks the server. Unit responses request private, no-store caching.

## E2 indexing and recovery

A queued job has one current version. Claiming it creates an attempt with a lease. Cancellation and claim compete for the same job row. A completed job returns its terminal state and a message after a late cancellation. Urgent status changes the order of waiting jobs. A running attempt retains its ID.

The worker publishes units in the same transaction that sets ready. A failed extraction publishes zero units. A retry of the same job creates a new attempt. An unlocked replacement creates a distinct version and job. Publication checks the current file, connected source, lease and attempt. A stale worker cannot publish after replacement or lease expiry.

Video checkpoints are durable per version and interval. A restarted worker reuses committed intervals from the current version and decodes missing intervals. The final set becomes visible together. Exact phrase search applies case-insensitive matching to MP4 and MOV transcripts and case-sensitive matching to document text. Both paths escape literal wildcard characters. The visual representation remains available through the version-checked thumbnail endpoint.

See the [E2 scenarios and dependency status](e2.md).

## E3 search

The shared publication query supplies current, ready units for every mode. Text search uses literal SQL predicates or passage-local token matching. Source, type and exclusion filters precede ranking and pagination. A glossary belongs to one source and is opt-in. Migration 005 adds the source and term uniqueness constraint.

A standalone image stores its recognized English label and oriented thumbnail in one unit. The label is available in image_text mode. The backfill endpoint checks the version before and after OCR. Speech uses only the transcript of each video interval. Visual retrieval reads thumbnail pixels and uses an optional local CLIP encoder. Reference bytes remain in memory. Model caches hold loaded weights only.

Hybrid search combines the available rankings by unit ID. It preserves different units with identical text and reports missing methods. The context scorer uses local Potion embeddings and a bounded wait. Inference results are rechecked against the publication query. Saved references use the unit and version IDs. See the [E3 report](e3.md) for scoring rules and evidence.
