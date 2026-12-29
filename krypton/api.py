"""Local ingestion API and development-only retrieval adapter."""
import secrets
from uuid import UUID
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse
from starlette.requests import ClientDisconnect
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy import select

from . import db, service, storage, sync
from .db import Batch, Job, Receipt, Source, Unit, Version


def authorize(credentials: HTTPAuthorizationCredentials | None = Depends(HTTPBearer(auto_error=False))):
    expected = db.setting("KRYPTON_TOKEN")
    if not expected or not credentials or not secrets.compare_digest(
        expected.encode(), credentials.credentials.encode()
    ):
        raise HTTPException(401, "Authorization required")


app = FastAPI(title="Krypton ingestion", dependencies=[Depends(authorize)])


@app.middleware("http")
async def local_ui(request: Request, call_next):
    if request.url.path == "/" and request.method == "GET":
        return FileResponse(Path(__file__).with_name("dev.html"))
    return await call_next(request)


class SourceInput(BaseModel):
    name: str


@app.post("/sources", status_code=201)
def create(body: SourceInput):
    item = service.create_source(body.name)
    return {"id": item.id, "name": item.name}


@app.get("/sources")
def sources():
    with db.Session() as session:
        rows = session.scalars(select(Source).where(Source.workspace == db.WORKSPACE, Source.connected))
        return [{"id": item.id, "name": item.name, "folder": item.folder, "paused": item.paused, "exclusions": item.exclusions} for item in rows]


@app.put("/sources/{source_id}/files", status_code=202)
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


@app.get("/sources/{source_id}/jobs")
def inventory(source_id: UUID):
    with db.Session() as session:
        service.source(session, source_id)
        rows = session.execute(service.jobs().where(Source.id == source_id).order_by(Job.created))
        return [service.job_status(row) for row in rows]


@app.get("/jobs/{job_id}")
def status(job_id: UUID):
    with db.Session() as session:
        row = session.execute(service.jobs().where(Job.id == job_id)).first()
        if not row:
            raise HTTPException(404, "Job unavailable")
        return service.job_status(row)


@app.post("/jobs/{job_id}/retry")
def retry(job_id: UUID):
    return service.control(job_id, "retry")


@app.get("/units")
def units(source_id: UUID | None = None, exact: str | None = Query(None, min_length=1, max_length=500)):
    """Development adapter for published units. No ranking or semantic retrieval."""
    query = service.published()
    if source_id:
        query = query.where(Source.id == source_id)
    if exact:
        query = query.where(Unit.content.contains(exact, autoescape=True))
    with db.Session() as session:
        return [service.passage(row) for row in session.execute(
            query.order_by(Version.id, Unit.ordinal).limit(100)
        )]


@app.get("/units/{unit_id}")
def resolve(unit_id: UUID, version_id: UUID):
    with db.Session() as session:
        row = session.execute(service.published().where(
            Unit.id == unit_id, Version.id == version_id
        )).first()
        if not row:
            raise HTTPException(404, "Source or version unavailable")
        return service.passage(row)





@app.get("/settings")
def limits():
    return {"max_bytes": db.LIMIT}


@app.patch("/sources/{source_id}")
def rename(source_id: UUID, body: SourceInput):
    return service.rename(source_id, body.name)


@app.post("/jobs/{job_id}/{action}")
def manage(job_id: UUID, action: Literal["urgent", "cancel"]):
    return service.control(job_id, action)


@app.put("/jobs/{job_id}/replacement", status_code=202)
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


@app.post("/sources/{source_id}/batches", status_code=201)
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


@app.get("/batches/{batch_id}")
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


@app.post("/uploads/{upload_id}/cancel")
def cancel_upload(upload_id: UUID):
    with db.Session.begin() as session:
        item, _ = pending(session, upload_id, lock=True)
        if item.state == "pending":
            item.state = "cancelled"
        return receipt_info(item)


@app.put("/uploads/{upload_id}")
async def transfer(upload_id: UUID, request: Request):
    with db.Session() as session:
        item, _ = pending(session, upload_id)
        if item.state != "pending":
            return receipt_info(item)
    error = None
    try:
        data = await receive(request)
    except ClientDisconnect:
        return cancel_upload(upload_id)
    except HTTPException as exc:
        error = exc.detail
    with db.Session.begin() as session:
        item, owner = pending(session, upload_id, lock=True)
        if item.state != "pending":
            return receipt_info(item)
        if not error:
            try:
                service.source(session, owner.id, lock=True)
                result = service.submit(session, owner, item.name, data)
                item.state = result["status"]
                item.job_id = result["job_id"]
            except storage.InvalidFile as exc:
                error = str(exc)
        if error:
            item.state = "rejected"
            item.error = error
        return receipt_info(item)


class FolderInput(SourceInput):
    folder: str


class FolderSettings(BaseModel):
    paused: bool | None = None
    exclusions: list[str] | None = None


@app.get("/folders/preview")
def preview(folder: str):
    return sync.preview(folder)


@app.post("/folders", status_code=201)
def connect(body: FolderInput):
    sync.preview(body.folder)
    item = service.create_source(body.name, body.folder)
    return {"id": item.id, "scan": sync.scan(item.id)}


@app.post("/sources/{source_id}/sync")
def synchronize(source_id: UUID):
    return sync.scan(source_id)


@app.patch("/sources/{source_id}/monitor")
def monitor(source_id: UUID, body: FolderSettings):
    return sync.configure(source_id, body.paused, body.exclusions, False)


@app.delete("/sources/{source_id}/monitor")
def disconnect(source_id: UUID, confirm: bool = False):
    return sync.configure(source_id, None, None, confirm)
