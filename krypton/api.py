"""Local ingestion API and development-only retrieval adapter."""
import secrets
from uuid import UUID
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy import and_, or_, select

from . import db, semantic, service, storage, sync
from .db import Batch, Job, Receipt, Source, Unit, Version


def authorize(credentials: HTTPAuthorizationCredentials | None = Depends(HTTPBearer(auto_error=False))):
    expected = db.setting("KRYPTON_TOKEN")
    if not expected or not credentials or not secrets.compare_digest(
        expected.encode(), credentials.credentials.encode()
    ):
        raise HTTPException(401, "Authorization required")


app = FastAPI(title="Krypton ingestion")
router = APIRouter(dependencies=[Depends(authorize)])


def no_store(response: Response):
    response.headers["Cache-Control"] = "private, no-store"


@app.get("/", include_in_schema=False)
def development_ui():
    return FileResponse(Path(__file__).with_name("dev.html"))


class SourceInput(BaseModel):
    name: str


@router.post("/sources", status_code=201)
def create(body: SourceInput):
    item = service.create_source(body.name)
    return {"id": item.id, "name": item.name}


@router.get("/sources")
def sources():
    with db.Session() as session:
        rows = session.scalars(select(Source).where(Source.workspace == db.WORKSPACE, Source.connected))
        return [{"id": item.id, "name": item.name, "folder": item.folder,
                 "paused": item.paused, "exclusions": item.exclusions} for item in rows]


@router.put("/sources/{source_id}/files", status_code=202)
async def upload(source_id: UUID, request: Request, name: str = Query(max_length=255)):
    """Send one file as an application/octet-stream body."""
    data = await receive(request)
    with db.Session.begin() as session:
        item = service.source(session, source_id, lock=True)
        if item.folder:
            raise HTTPException(409, "Use folder synchronization for this source")
        try:
            return service.submit(session, item, name, data)
        except storage.InvalidFile as exc:
            raise HTTPException(422, str(exc)) from None


async def receive(request: Request) -> bytes:
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > db.LIMIT:
            raise HTTPException(413, f"File exceeds {db.LIMIT} bytes")
        data.extend(chunk)
    return bytes(data)


@router.get("/sources/{source_id}/jobs")
def inventory(source_id: UUID):
    with db.Session() as session:
        service.source(session, source_id)
        rows = session.execute(service.jobs().where(Source.id == source_id).order_by(Job.created))
        return [service.job_status(row) for row in rows]


@router.get("/jobs/{job_id}")
def status(job_id: UUID):
    with db.Session() as session:
        row = session.execute(service.jobs().where(Job.id == job_id)).first()
        if not row:
            raise HTTPException(404, "Job unavailable")
        return service.job_status(row)


@router.post("/jobs/{job_id}/retry")
def retry(job_id: UUID):
    return service.control(job_id, "retry")


@router.get("/units", dependencies=[Depends(no_store)])
def units(source_id: UUID | None = None, exact: str | None = Query(None, min_length=1, max_length=500),
          semantic_query: str | None = Query(None, alias="semantic", min_length=1, max_length=500),
          kind: str | None = None, offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)):
    """List ready units or search by one nonblank exact or semantic phrase."""
    if exact is not None and semantic_query is not None:
        raise HTTPException(422, "Choose one search mode")
    if any(value is not None and not value.strip() for value in (exact, semantic_query)):
        raise HTTPException(422, "Enter a nonblank query")
    query = service.published()
    if source_id:
        query = query.where(Source.id == source_id)
    if kind:
        query = query.where(Version.kind == kind)
    if exact:
        # Speech recognition supplies sentence casing independently of the spoken words.
        transcript = Version.kind.in_(("mp4", "mov"))
        query = query.where(or_(
            and_(transcript, Unit.content.icontains(exact, autoescape=True)),
            and_(~transcript, Unit.content.contains(exact, autoescape=True)),
        ))
    with db.Session() as session:
        if semantic_query:
            return semantic.rank(session, query, semantic_query, offset, limit)
        return [service.passage(row) for row in session.execute(
            query.order_by(Version.id, Unit.ordinal).offset(offset).limit(limit)
        )]


@router.get("/units/{unit_id}", dependencies=[Depends(no_store)])
def resolve(unit_id: UUID, version_id: UUID):
    with db.Session() as session:
        row = session.execute(service.published().where(
            Unit.id == unit_id, Version.id == version_id
        )).first()
        if not row:
            raise HTTPException(404, "Source or version unavailable")
        return service.passage(row)





@router.get("/settings")
def limits():
    return {"max_bytes": db.LIMIT}


@router.patch("/sources/{source_id}")
def rename(source_id: UUID, body: SourceInput):
    return service.rename(source_id, body.name)


@router.post("/jobs/{job_id}/{action}")
def manage(job_id: UUID, action: Literal["urgent", "cancel"]):
    return service.control(job_id, action)


@router.put("/jobs/{job_id}/replacement", status_code=202)
async def replace(job_id: UUID, request: Request):
    data = await receive(request)
    try:
        return service.replace_failed(job_id, data)
    except storage.InvalidFile as exc:
        raise HTTPException(422, str(exc)) from None


class BatchInput(BaseModel):
    names: list[str] = Field(min_length=1, max_length=100)


def receipt_info(item: Receipt) -> dict:
    return {"id": item.id, "name": item.name, "status": item.state,
            "error": item.error, "job_id": item.job_id}


@router.post("/sources/{source_id}/batches", status_code=201)
def create_batch(source_id: UUID, body: BatchInput):
    with db.Session.begin() as session:
        owner = service.source(session, source_id)
        if owner.folder:
            raise HTTPException(409, "Use folder synchronization for this source")
        batch = Batch(source_id=source_id)
        session.add(batch)
        session.flush()
        items = [Receipt(batch_id=batch.id, name=name) for name in body.names]
        session.add_all(items)
        session.flush()
        return {"id": batch.id, "files": [receipt_info(item) for item in items]}


@router.get("/batches/{batch_id}")
def receipt(batch_id: UUID):
    with db.Session() as session:
        batch = session.get(Batch, batch_id)
        if not batch:
            raise HTTPException(404, "Batch unavailable")
        service.source(session, batch.source_id)
        items = session.scalars(select(Receipt).where(Receipt.batch_id == batch_id))
        return {"id": batch.id, "files": [receipt_info(item) for item in items]}


def pending(session, key: UUID, lock: bool = False):
    query = (select(Receipt, Source).join(Batch, Receipt.batch_id == Batch.id)
             .join(Source, Batch.source_id == Source.id)
             .where(Receipt.id == key, Source.workspace == db.WORKSPACE, Source.connected))
    row = session.execute(query.with_for_update(of=Receipt) if lock else query).first()
    if not row:
        raise HTTPException(404, "Upload unavailable")
    return row


@router.post("/uploads/{upload_id}/cancel")
def cancel_upload(upload_id: UUID):
    with db.Session.begin() as session:
        item, _ = pending(session, upload_id, lock=True)
        if item.state == "pending":
            item.state = "cancelled"
        return receipt_info(item)


def transfer_status(upload_id: UUID):
    with db.Session() as session:
        item, _ = pending(session, upload_id)
        return receipt_info(item)


@router.put("/uploads/{upload_id}")
async def transfer(upload_id: UUID, request: Request):
    existing = await run_in_threadpool(transfer_status, upload_id)
    if existing["status"] != "pending":
        return existing
    try:
        data = await receive(request)
    except ClientDisconnect:
        return await run_in_threadpool(cancel_upload, upload_id)
    except HTTPException as exc:
        return await run_in_threadpool(complete_transfer, upload_id, b"", exc.detail)
    return await run_in_threadpool(complete_transfer, upload_id, data)


def complete_transfer(upload_id: UUID, data: bytes, error: str | None = None):
    with db.Session.begin() as session:
        item, owner = pending(session, upload_id, lock=True)
        if item.state != "pending":
            return receipt_info(item)
        if not error:
            try:
                service.source(session, owner.id, lock=True)
                with session.begin_nested():
                    result = service.submit(session, owner, item.name, data)
                item.state = result["status"]
                item.job_id = result["job_id"]
            except storage.InvalidFile as exc:
                error = str(exc)
            except OSError:
                error = "Could not store file. Check local storage and retry."
        if error:
            item.state = "rejected"
            item.error = error
        return receipt_info(item)


class FolderInput(SourceInput):
    folder: str
    exclusions: list[str] = Field(default_factory=list)


class FolderSettings(BaseModel):
    paused: bool | None = None
    exclusions: list[str] | None = None


@router.get("/folders/preview")
def preview(folder: str, exclusions: list[str] = Query(default_factory=list)):
    return sync.preview(folder, exclusions)


@router.post("/folders", status_code=201)
def connect(body: FolderInput):
    exclusions = [sync.relative(value).as_posix() for value in body.exclusions]
    sync.preview(body.folder, exclusions)
    item = service.create_source(body.name, body.folder, exclusions)
    return {"id": item.id, "scan": sync.scan(item.id)}


@router.post("/sources/{source_id}/sync")
def synchronize(source_id: UUID):
    return sync.scan(source_id)


@router.patch("/sources/{source_id}/monitor")
def monitor(source_id: UUID, body: FolderSettings):
    return sync.configure(source_id, body.paused, body.exclusions, False)


@router.delete("/sources/{source_id}/monitor")
def disconnect(source_id: UUID, confirm: bool = False):
    return sync.configure(source_id, None, None, confirm)


@router.get("/units/{unit_id}/thumbnail")
def thumbnail(unit_id: UUID, version_id: UUID):
    with db.Session() as session:
        row = session.execute(service.published().where(
            Unit.id == unit_id, Version.id == version_id, Unit.artifact.is_not(None)
        )).first()
        if not row:
            raise HTTPException(404, "Thumbnail unavailable")
        return FileResponse(storage.path(row[-1].artifact), media_type="image/png",
                            headers={"Cache-Control": "private, no-store"})


app.include_router(router)
