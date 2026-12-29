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

- **Part 2** consumes published units with workspace, source, file, version and unit IDs, filename, type, content, representation and location. A PDF page is physical and one-based. Character ranges are zero-based, half-open Unicode code point offsets in the decoded text or extracted document stream. Video times are seconds, with start inclusive and end exclusive. Search ranking and semantic retrieval belong to Part 2. The development exact-match adapter checks visibility and location.
- **Part 3** owns authentication and the production UI. The local API uses a single configured workspace and a private bearer token. Every request checks scope before looking up content. A missing or superseded reference returns an unavailable response. The development interface is for loopback use.
- **Part 4** can run workers against the PostgreSQL queue. A job moves from queued to processing to ready or failed. A queued job can be cancelled. A failed job can be retried with a new attempt. An abandoned attempt can be reclaimed after its lease expires. PostgreSQL row locks serialize retries and publication. A worker must never publish using an expired or superseded claim.

These are proposed contracts for integration. US08 depends on US04, US13 on US05 and both search modes, US14 on US05, and US53 on US16. Contract checks cover the local boundaries until the other teams connect their services.
